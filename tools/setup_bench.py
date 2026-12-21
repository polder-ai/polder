"""The setup wizard's "Test this computer" step: a short inference benchmark (#313).

Run by run-all as the one step of the ``benchmark`` setup job (``tools/setup_jobs.py``), never by
the gateway. It measures one serving profile whose models are already on this computer (it never
downloads anything) with the method of ``tools/bench-inference.py``: one synthetic RAG-sized
prompt (generated here, no document is read), temperature 0, prompt cache off, the server's own
timings. It reports the time to the first token and the generation speed and compares them with
the thresholds of ``setup_jobs.benchmark`` in ``tools/run-all.yaml``:

* slower than ``slow_ttft_s`` or ``slow_generation_tok_s``: a smaller profile that runs here;
* at least as fast as ``fast_ttft_s`` and ``fast_generation_tok_s``: a larger one that runs here;
* otherwise: keep the profile.

It recommends only; it never changes the profile. The result is recorded in ``state.json`` under
``benchmark`` (:func:`polder_sdk.profile.record_benchmark`).

The server: when Polder's own inference server runs (the port of ``services.inference``) and
already holds the profile's model, that server is measured. When it holds another model, the
step refuses: a second model next to it could exhaust the memory. Otherwise the step starts
llama-server exactly as run-all would (``_resolve_llama_server``: the profile's build, model,
context, and pin check) on 127.0.0.1 and a free port, with a random API key in its environment,
and always stops it: on success, on failure, and on a cancel or a timeout, where run-all kills
the step's process group (POSIX) and a kill-on-close job object ends the server (Windows).
"""

from __future__ import annotations

import contextlib
import copy
import itertools
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import yaml

import win_supervision
from polder_sdk.net import ENV_LLAMA_API_KEY, is_loopback_url, without_llama_arg_env
from polder_sdk.profile import Profile, memory_floor

#: The block of tools/run-all.yaml this step reads (under ``setup_jobs``).
CONFIG_KEY = "benchmark"
INFERENCE_SERVICE = "inference"
LOOPBACK = "127.0.0.1"
#: How long a started server gets to exit after a terminate before it is killed.
STOP_WAIT_S = 10.0
HEALTH_POLL_S = 1.0
#: Seconds a connection to the inference port may take before the port counts as free.
CONNECT_TIMEOUT_S = 2.0
#: The variable llama-server reads its API key from (run-all's ``LLAMA_SERVER_KEY_ENV``).
DEFAULT_KEY_ENV = "LLAMA_API_KEY"
#: Seconds the job runner adds to ``timeout_s`` before it kills the step: the step stops itself
#: first, so the server is stopped by the step's own ``finally`` in the normal case.
RUNNER_GRACE_S = 30.0
#: How many times the test server is started when it exits because another process took its port
#: between the free-port probe and its start (#313).
START_ATTEMPTS = 3


class BenchStepError(Exception):
    """Why the benchmark cannot run or failed; safe to show (no key, no prompt).

    ``code`` names the reason for a page in another language (``setup.job.errors.<code>`` in
    the wizard), ``params`` the values it names; the message stays the English text, the
    fallback. Without a code, ``code`` is None.
    """

    def __init__(self, message: str, code: str | None = None, **params: Any) -> None:
        super().__init__(message)
        self.code = code
        self.params: dict[str, Any] = params


class ServerExitedError(BenchStepError):
    """The server started for the test exited while the model loaded."""


@dataclass(frozen=True)
class BenchConfig:
    """``setup_jobs.benchmark`` of tools/run-all.yaml."""

    prompt_tokens: int
    output_tokens: int
    timeout_s: float
    slow_ttft_s: float
    slow_generation_tok_s: float
    fast_ttft_s: float
    fast_generation_tok_s: float


_INT_RANGES = {"prompt_tokens": (100, 32_000), "output_tokens": (8, 1024)}
_FLOAT_RANGES = {
    "timeout_s": (30.0, 900.0),
    "slow_ttft_s": (0.1, 600.0),
    "slow_generation_tok_s": (0.1, 10_000.0),
    "fast_ttft_s": (0.1, 600.0),
    "fast_generation_tok_s": (0.1, 10_000.0),
}


def parse_bench_config(raw: object, source: str = "tools/run-all.yaml") -> BenchConfig:
    """Validate the block; ValueError names the key. Every key is required (no hidden default)."""
    where = f"{source}: setup_jobs.{CONFIG_KEY}"
    if not isinstance(raw, dict):
        raise ValueError(f"{where} is missing or not a mapping")
    known = set(_INT_RANGES) | set(_FLOAT_RANGES)
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ValueError(f"{where}: unknown keys {', '.join(map(str, unknown))}")
    values: dict[str, Any] = {}
    for key, (low, high) in {**_INT_RANGES, **_FLOAT_RANGES}.items():
        value = raw.get(key)
        whole = key in _INT_RANGES
        number = value if isinstance(value, int | float) and not isinstance(value, bool) else None
        if number is None or (whole and not isinstance(number, int)) or not low <= number <= high:
            kind = "a whole number" if whole else "a number"
            raise ValueError(f"{where}.{key} must be {kind} from {low:g} to {high:g}")
        values[key] = int(number) if whole else float(number)
    config = BenchConfig(**values)
    if config.fast_ttft_s > config.slow_ttft_s:
        raise ValueError(f"{where}: fast_ttft_s must not be above slow_ttft_s")
    if config.fast_generation_tok_s < config.slow_generation_tok_s:
        raise ValueError(f"{where}: fast_generation_tok_s must not be below slow_generation_tok_s")
    return config


def load_bench_config(root: Path) -> BenchConfig:
    """The block from this installation's own tools/run-all.yaml."""
    path = root / "tools" / "run-all.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    block = raw.get("setup_jobs") if isinstance(raw, dict) else None
    return parse_bench_config(block.get(CONFIG_KEY) if isinstance(block, dict) else None)


# --- the recommendation --------------------------------------------------------------------------


def profile_ladder(profiles: Sequence[Profile], fitting: Sequence[str], current: str) -> list[str]:
    """The ids in ``fitting`` (serving profiles that run here), smallest memory floor first.

    Only one profile per language model (``inference.model``) stays, so "smaller" and "larger"
    always name another model (#377): ``current``; else one made for particular hardware (a
    non-empty ``match``); else the one listed first in ``fitting``, which starts with the best
    matches for this computer. A profile without an inference model is never merged.
    """
    by_id = {profile.id: profile for profile in profiles}
    known = [pid for pid in dict.fromkeys(fitting) if pid in by_id]
    kept: list[str] = []
    models: set[str] = set()
    # A stable sort: profiles that rank the same keep their order in ``fitting``.
    for pid in sorted(known, key=lambda pid: (pid != current, not by_id[pid].match)):
        model = (by_id[pid].runtime.get("inference") or {}).get("model")
        if model in models:
            continue
        if model:
            models.add(model)
        kept.append(pid)
    return sorted(kept, key=lambda pid: (memory_floor(by_id[pid]) or 0.0, pid))


def recommend(
    ttft_s: float, generation_tok_s: float, config: BenchConfig, current: str, ladder: Sequence[str]
) -> dict[str, Any]:
    """``{speed, verdict, profile}``: speed slow|ok|fast; verdict keep|smaller|larger.

    ``ladder`` is :func:`profile_ladder`'s list, smallest first. A slow result
    with no smaller profile, or a fast one with no larger profile, keeps the profile.
    """
    slow = ttft_s > config.slow_ttft_s or generation_tok_s < config.slow_generation_tok_s
    fast = ttft_s <= config.fast_ttft_s and generation_tok_s >= config.fast_generation_tok_s
    speed = "slow" if slow else "fast" if fast else "ok"
    index = ladder.index(current) if current in ladder else -1
    if slow and index > 0:
        return {"speed": speed, "verdict": "smaller", "profile": ladder[index - 1]}
    if fast and 0 <= index < len(ladder) - 1:
        return {"speed": speed, "verdict": "larger", "profile": ladder[index + 1]}
    return {"speed": speed, "verdict": "keep", "profile": current}


# --- the server ----------------------------------------------------------------------------------


def free_port(host: str = LOOPBACK) -> int:
    """A port no one listens on right now, on loopback."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((host, 0))
        return int(probe.getsockname()[1])


def _bind_args(cmd: Sequence[str]) -> tuple[str | None, str | None]:
    host = port = None
    for flag, value in itertools.pairwise(cmd):
        if flag == "--host":
            host = value
        elif flag == "--port":
            port = value
    return host, port


def _with_port(cmd: Sequence[str], port: int) -> list[str]:
    """``cmd`` with the value of ``--port`` replaced by ``port``."""
    out = list(cmd)
    for index, flag in enumerate(out[:-1]):
        if flag == "--port":
            out[index + 1] = str(port)
    return out


@contextlib.contextmanager
def started_server(
    cmd: Sequence[str],
    env: Mapping[str, str],
    *,
    popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
    platform: str = sys.platform,
) -> Iterator[subprocess.Popen[bytes]]:
    """Start ``cmd`` (a llama-server bound to loopback) and always stop it again.

    Refuses a command whose ``--host`` is not 127.0.0.1. The server's output is discarded: it
    could echo a prompt. On Windows the process joins a kill-on-close job object held by this
    process, so it dies with the step even when run-all kills the step; when that job object
    cannot be made or joined, the server is stopped at once and BenchStepError raised.
    """
    host, _port = _bind_args(cmd)
    if host != LOOPBACK:
        raise BenchStepError(
            "the inference server for the test must bind to 127.0.0.1", "benchmark_not_loopback"
        )
    proc = popen(
        list(cmd),
        env=dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    job: int | None = None
    try:
        if platform == "win32":
            job = _kill_on_close(proc.pid)
        yield proc
    finally:
        stop_server(proc)
        if job is not None:
            win_supervision.close_handle(job)


def _kill_on_close(pid: int) -> int:
    """A kill-on-close job object holding ``pid``; BenchStepError when it cannot be made."""
    handle, reason = win_supervision.create_kill_on_close_job()
    if handle is None:
        raise BenchStepError(
            f"the test server cannot be tied to this test ({reason}); not run",
            "benchmark_server_not_tied",
            reason=reason,
        )
    ok, why = win_supervision.assign_pid_to_job(handle, pid)
    if not ok:
        win_supervision.close_handle(handle)
        raise BenchStepError(
            f"the test server cannot be tied to this test ({why}); not run",
            "benchmark_server_not_tied",
            reason=why,
        )
    return handle


def stop_server(proc: subprocess.Popen[bytes]) -> None:
    """Terminate, wait, then kill; never raises."""
    if proc.poll() is not None:
        return
    with contextlib.suppress(OSError):
        proc.terminate()
    try:
        proc.wait(STOP_WAIT_S)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(STOP_WAIT_S)


# --- the measurement -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Measured:
    prompt_tokens: int
    prompt_tok_s: float
    generation_tok_s: float
    ttft_s: float


def wait_ready(
    bench: ModuleType,
    server: Any,
    deadline: float,
    proc: subprocess.Popen[bytes] | None = None,
) -> None:
    """Poll /health until the model is loaded; BenchStepError at ``deadline``, or at once when
    ``proc`` (the server started for the test) has exited."""
    while True:
        if proc is not None and proc.poll() is not None:
            raise ServerExitedError(
                f"the inference server stopped while it loaded the model (exit code "
                f"{proc.returncode}); the model may not fit this computer",
                "benchmark_server_exited",
                exit_code=proc.returncode,
            )
        try:
            server.health()
            return
        except bench.BenchError as exc:
            if time.monotonic() >= deadline:
                raise BenchStepError(
                    "the inference server did not get ready in time (the model may be too "
                    "large for this computer)",
                    "benchmark_server_not_ready",
                ) from exc
        time.sleep(HEALTH_POLL_S)


def measure_once(bench: ModuleType, server: Any, config: BenchConfig) -> Measured:
    """Calibrate, warm up, then one request of ``prompt_tokens``; tools/bench-inference.py's way."""
    run_id = secrets.token_hex(4)
    info = server.props()
    calibration = bench.calibrate(server)
    warmup = bench.parse_timings(
        server.chat(
            bench.build_messages(bench.WARMUP_PASSAGES, f"Benchmark {run_id} warm-up."),
            bench.WARMUP_OUTPUT_TOKENS,
        )
    )
    calibration = bench.with_template_overhead(calibration, warmup.prompt_n)
    steps = bench.plan([config.prompt_tokens], calibration, info.n_ctx, config.output_tokens)
    planned = [step for step in steps if isinstance(step, bench.Planned)]
    if not planned:
        raise BenchStepError(
            f"a {config.prompt_tokens}-token prompt does not fit the server's context",
            "benchmark_prompt_too_large",
            tokens=config.prompt_tokens,
        )
    [result] = bench.measure(server, planned, 1, config.output_tokens, run_id)
    return Measured(
        prompt_tokens=int(result.prompt_tokens),
        prompt_tok_s=round(float(result.prompt_per_s), 1),
        generation_tok_s=round(float(result.gen_per_s), 1),
        ttft_s=round(float(result.ttft_s), 2),
    )


# --- the step ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Target:
    """The profile to test and how to reach or start its server."""

    profile_id: str
    model_file: Path
    running_url: str | None
    command: list[str]
    env: dict[str, str]
    #: Where llama-server reads its API key (run-all's ``LLAMA_SERVER_KEY_ENV``).
    key_env: str = DEFAULT_KEY_ENV


def inference_spec(root: Path, profile_id: str) -> dict[str, Any]:
    """``services.inference`` of the inventory run-all would use for ``profile_id``."""
    tools = root / "tools"
    path = tools / f"run-all.{profile_id}.yaml"
    if not path.is_file():
        path = tools / "run-all.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    services = raw.get("services") if isinstance(raw, dict) else None
    spec = services.get(INFERENCE_SERVICE) if isinstance(services, dict) else None
    if not isinstance(spec, dict) or spec.get("type") != "llama-server":
        raise BenchStepError(
            f"{path.name} has no llama-server `{INFERENCE_SERVICE}` service",
            "benchmark_no_inference_service",
            file=path.name,
        )
    return spec


def build_target(run_all: ModuleType, profile: Profile, spec: dict[str, Any], port: int) -> Target:
    """The llama-server command run-all would start for ``profile``, on ``port``."""
    spec = copy.deepcopy(spec)
    spec["port"] = port
    # run-all's resolver reads these globals; this step's own copy of run-all is set here.
    setattr(run_all, "ACTIVE_PROFILE", profile)  # noqa: B010
    setattr(run_all, "MODELS_DIR", run_all.configured_models_dir())  # noqa: B010
    settings = run_all.llama_settings(spec, profile)
    resolved = run_all._resolve_llama_server(INFERENCE_SERVICE, spec)
    return Target(
        profile_id=profile.id,
        model_file=run_all.model_file(settings.model),
        running_url=None,
        command=list(resolved.cmd),
        env={str(k): str(v) for k, v in (resolved.env or {}).items()},
        key_env=resolved.llama_key_env or run_all.LLAMA_SERVER_KEY_ENV,
    )


def port_in_use(url: str) -> bool:
    """Whether anything accepts a TCP connection at ``url``'s host and port."""
    parts = urllib.parse.urlsplit(url)
    host, port = parts.hostname, parts.port
    if not host or port is None:
        return False
    try:
        with socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_S):
            return True
    except OSError:
        return False


def running_server(bench: ModuleType, url: str | None, model_name: str, deadline: float) -> str:
    """What runs on Polder's inference port ``url``.

    ``""``: nothing accepts connections there (or no port is configured), so a server may be
    started for the test. ``held``: a llama-server there serves ``model_name``. ``other``: it
    serves another model. ``unknown``: something accepts connections but the check failed (not
    ready, a key it wants, no answer in time): no second model is started next to it.
    """
    if not url:
        return ""
    if not is_loopback_url(url):
        return "unknown"
    if not port_in_use(url):
        return ""
    server = bench.LlamaServer(url, 5.0, deadline=deadline)
    try:
        server.health()
        info = server.props()
    except bench.BenchError:
        return "unknown"
    if info.model == bench.UNKNOWN:
        return "other"
    return "held" if info.model == model_name else "other"


def run_benchmark(
    *,
    bench: ModuleType,
    config: BenchConfig,
    profile_id: str,
    command: Sequence[str] | None,
    model_name: str,
    running_url: str | None,
    progress: Callable[[str], None],
    server_env: Mapping[str, str] | None = None,
    key_env: str = DEFAULT_KEY_ENV,
    popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
    platform: str = sys.platform,
    pick_port: Callable[[], int] = free_port,
) -> tuple[Measured, str]:
    """Measure ``profile_id``'s model; ``(numbers, source)`` with source ``running|started``.

    ``running_url`` is Polder's inference port. ``command`` is the llama-server argv to start
    (on a free port of its own), only when nothing accepts connections on ``running_url``; it
    gets ``server_env`` (the service's ``env`` in run-all.yaml) and a random API key in
    ``key_env``. Every request gets only the time left of ``config.timeout_s``. A server that
    exits because another process took its port is started again on a port from ``pick_port``, up
    to ``START_ATTEMPTS`` times in all.
    """
    deadline = time.monotonic() + config.timeout_s
    found = running_server(bench, running_url, model_name, deadline)
    if found == "held":
        assert running_url is not None
        progress("measuring")
        server = bench.LlamaServer(running_url, config.timeout_s, deadline=deadline)
        return measure_once(bench, server, config), "running"
    if found == "other":
        raise BenchStepError(
            "Polder's inference server runs another model; stop Polder or test the profile it runs",
            "benchmark_other_model_running",
        )
    if found == "unknown":
        raise BenchStepError(
            "something answers on Polder's inference port, but it could not be checked (still "
            "loading, or it wants another key); the test does not start a second model next to "
            "it. Try again once Polder is up, or stop Polder first",
            "benchmark_port_answers",
        )
    if command is None:
        raise BenchStepError("no llama-server to start", "benchmark_no_server")
    key = secrets.token_urlsafe(24)
    # Like run-all's llama-server children: LLAMA_ARG_* from the shell is ignored, the profile's
    # own `env` is not.
    env = {**without_llama_arg_env(os.environ), **(server_env or {}), key_env: key}
    progress("loading")
    for attempt in range(1, START_ATTEMPTS + 1):
        _host, port = _bind_args(command)
        url = f"http://{LOOPBACK}:{port}"
        try:
            with started_server(command, env, popen=popen, platform=platform) as proc:
                server = bench.LlamaServer(
                    url, config.timeout_s, deadline=deadline, environ={ENV_LLAMA_API_KEY: key}
                )
                wait_ready(bench, server, deadline, proc)
                progress("measuring")
                return measure_once(bench, server, config), "started"
        except ServerExitedError as exc:
            # Only a start that lost its port is retried: the port is free to probe, but
            # another process can take it before the server binds. Any other exit is final.
            if not port_in_use(url):
                raise
            if attempt == START_ATTEMPTS or time.monotonic() >= deadline:
                raise ServerExitedError(
                    f"the inference server for the test could not start: port {port} is taken "
                    "by another program. Close that program, or try again",
                    "benchmark_port_taken",
                    port=port,
                ) from exc
            command = _with_port(command, pick_port())
    raise AssertionError("unreachable")  # pragma: no cover


def result_entry(
    measured: Measured,
    *,
    profile_id: str,
    model: str,
    source: str,
    advice: Mapping[str, Any],
    config: BenchConfig,
) -> dict[str, Any]:
    """What the job returns and ``state.json`` records under ``benchmark``."""
    return {
        "profile": profile_id,
        "model": model,
        "source": source,
        **asdict(measured),
        "output_tokens": config.output_tokens,
        "speed": advice["speed"],
        "verdict": advice["verdict"],
        "recommended_profile": advice["profile"],
        "thresholds": {
            "slow_ttft_s": config.slow_ttft_s,
            "slow_generation_tok_s": config.slow_generation_tok_s,
            "fast_ttft_s": config.fast_ttft_s,
            "fast_generation_tok_s": config.fast_generation_tok_s,
        },
    }
