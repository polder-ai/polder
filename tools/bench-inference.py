#!/usr/bin/env python3
"""Operator tool: measure how fast the local llama-server reads a prompt and writes an answer.

Sends synthetic prompts of growing size to the inference server (the one run-all starts, by
default on 127.0.0.1) and reports, per prompt size, the prompt speed (tokens per second), the
generation speed (tokens per second), and the time to the first token. The numbers come from the
`timings` the server itself reports, so they hold the model's own work and no network or Python
overhead. The result is a block you paste under `measured:` in a system profile, so a profile
carries measurements instead of guesses.

    uv run python tools/bench-inference.py
    uv run python tools/bench-inference.py --sizes 100,1000,4000 --repeats 5
    uv run python tools/bench-inference.py --output-tokens 512 --profile amd-unified-64gb

Run it while the system is up (`polder start`, or run-all in another terminal) and idle: a
pipeline or a question that runs at the same time is measured with it. The tool finds the server
on `services.inference.port` of `tools/run-all.<profile>.yaml` (else `tools/run-all.yaml`);
`--url` overrides that.

How it measures: one chat request per repeat (`/v1/chat/completions`, temperature 0, prompt cache
off, end-of-sequence ignored so every answer has exactly the asked number of tokens). Every
prompt starts with a line that differs per request, so no earlier request can be reused. One tiny
warm-up request runs first and is discarded; it also tells the tool how many tokens the chat
template adds, so a size is the prompt the server sees and not only the text. The table reports
the median of the repeats. A size that does not fit the server's context is skipped and noted.
The prompt tokens in the table are what the server counted, not the target.

The API key of a local llama-server: run-all starts it with a random key. This tool reads it the
way the other clients do (`POLDER_LLAMA_API_KEY`, else the key file of the installed inference
tiers, else run-all's owner-only run file) and sends it to loopback only. It is never printed.
Without `--allow-remote` a server on another machine is refused before any connection; with it, no
key is sent.

More modes, one measurement each (see docs/operations/maintenance.md):

    --parallel N     N answers at the same time, each of the first --sizes value (#464): per
                     request the time to the first token, the generation speed, and whether it
                     failed or was cut short. The answers are streamed, so the table also has the
                     time on this side of the connection: "wall TTFT" holds the wait for a free
                     slot, which the server's own time leaves out (#482). --repeats rounds, one
                     by default. Exit 1 when one failed.
    --prefix-reuse   per repeat two requests with the same system prompt (the first --sizes
                     value) and different questions, prompt cache on (#434): the time to the
                     first token cold and warm, and how many tokens the second one reused.
    --alternate      conversations that take turns, prompt cache on, --repeats turns each (#512):
                     per turn the time to the first token and the tokens reused. One conversation
                     more than the server has slots, so that each turn finds its slot taken and
                     only a prompt kept outside the slots can be reused. --conversations overrides
                     the number; without more conversations than slots there is no verdict.
    --label NAME     names the server variant under test (for example spec-ngram-mod, #468) in
                     the output and the block; start the server with that variant first.

Two modes measure the fusion service instead of the inference server, with --fusion-url URL and
the clock on this side only:

    --parallel N     N synthetic questions with snippets to POST /synthesize/stream at once (#529).
    --rewrite        --repeats follow-ups to POST /rewrite, one after the other (#433): the wait
                     at p50 and p95, how many ran into --rewrite-timeout-ms, and whether the p95
                     stays within --max-wait-s. A PASS needs enough requests and rewrites.

A setting that needs a restart takes two runs, and the second gives the verdict (#512, #529):

    --json FILE      (--parallel, --alternate) store the numbers of this run.
    --compare FILE   (--parallel, --alternate) compare this run with such a file, made with the
                     same options, model, and (with --fusion-url) profile, and say whether
                     this one is better or as fast. A difference below --margin counts as none.

With --fusion-url, --json and --compare ask the local inference server for the name of its model,
because fusion does not tell it.

A verdict is part of the output and never changes the exit code.

Exit codes: 0 done; 1 a request failed or the server reported no usable timings (no block is
printed); 2 wrong usage; 3 the server is unreachable, still loading, or wants a key; 130 Ctrl+C.

Privacy: the text is fully synthetic (generated in this script); no document, export, or
database is ever read. Only ASCII is printed.
"""

from __future__ import annotations

import argparse
import dataclasses
import http.client
import json
import math
import re
import secrets
import statistics
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path, PurePath, PureWindowsPath
from typing import Any

import yaml

from polder_sdk.hardware import detect_hardware
from polder_sdk.net import direct_opener, is_loopback_url, llama_auth_headers
from polder_sdk.profile import ProfileError, active_profile_id, read_profile_state
from polder_sdk.runfile import read_run_file, run_file

TOOLS_DIR = Path(__file__).resolve().parent
TOOL_NAME = "tools/bench-inference.py"
RUN_ALL_FILE = "run-all.yaml"
INFERENCE_SERVICE = "inference"

DEFAULT_SIZES = (100, 1000, 4000, 7000)
DEFAULT_REPEATS = 3
DEFAULT_OUTPUT_TOKENS = 128
DEFAULT_TIMEOUT_S = 900.0
#: Bounds on what the options accept, so a typo cannot start a benchmark that never ends.
MAX_SIZE_TOKENS = 1_000_000
MAX_SIZES = 20
MAX_REPEATS = 50
MAX_OUTPUT_TOKENS = 8192
MAX_TIMEOUT_S = 86_400.0
#: The discarded warm-up: a tiny prompt and a short answer.
WARMUP_PASSAGES = 2
WARMUP_OUTPUT_TOKENS = 16
#: What one passage may weigh in tokens; a tokenizer outside this range is not believed (a
#: hostile or broken one could otherwise make the tool build millions of passages).
MIN_TOKENS_PER_PASSAGE = 5.0
MAX_TOKENS_PER_PASSAGE = 500.0
#: Passages in the sample that tells how many tokens one passage is.
CALIBRATION_PASSAGES = 20
#: Room left for the error of the token estimate when a size is checked against the context.
CONTEXT_MARGIN = 0.03
#: A request that reused more than this share of its prompt from the cache is flagged.
CACHE_HIT_SHARE = 0.05
#: Concurrent answers --parallel may send.
MAX_PARALLEL = 16
#: --compare: a smaller share, or a smaller time, is noise and not a difference.
DEFAULT_MARGIN = 0.10
NOISE_S = 0.1
#: The version of the file --json writes and --compare reads.
SAVED_FORMAT = 1
#: --alternate: the fewest turns per conversation (the second is the first that can reuse any).
MIN_ALTERNATE_TURNS = 2
#: --alternate: conversations the option accepts, one letter each.
MAX_CONVERSATIONS = 26
#: --parallel with --fusion-url: the snippets of one question, as many as the gateway keeps after
#: reranking by default, and what a token is taken for (fusion has no tokenizer to ask).
FUSION_SNIPPETS = 5
CHARS_PER_TOKEN = 4
#: --rewrite: requests without --repeats (three give no p95), and what /rewrite accepts.
DEFAULT_REWRITE_REPEATS = 20
DEFAULT_REWRITE_TIMEOUT_MS = 1000
#: The longest p95 wait of a rewrite that passes: "1 second or less" in #433.
DEFAULT_MAX_WAIT_S = 1.0
#: The fewest waits that have a p95 of their own: with fewer, the nearest rank is the slowest.
MIN_REWRITE_WAITS = 20
#: The least share of the follow-ups that must be rewritten: an empty answer can be fast too.
MIN_REWRITTEN_SHARE = 0.5
MIN_REWRITE_TIMEOUT_MS = 100
MAX_REWRITE_TIMEOUT_MS = 10_000
#: The gateway sends the start of an earlier answer to /rewrite, at most this many characters.
REWRITE_ANSWER_CHARS = 600
#: Answers of /rewrite that are a result, not a failure: busy, not ready, and the timeout.
REWRITE_MISSES = (429, 503, 504)
#: What a --label may look like (it lands in the block as a YAML string).
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._=+-]{0,63}")

HEALTH_TIMEOUT_S = 10.0
#: At most this much of a server answer is read; a larger answer is an error.
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
#: The same for a streamed answer: every token is an event of a few hundred bytes.
MAX_STREAM_BYTES = 32 * 1024 * 1024
MAX_ERROR_BYTES = 4096
MAX_ERROR_TEXT = 200
MAX_LABEL = 80
POLL_S = 0.5

EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_UNREACHABLE = 3
EXIT_INTERRUPTED = 130

UNKNOWN = "unknown"
#: What a profile id looks like (it is also part of a file name).
PROFILE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
#: A long run of key-like characters in a server error text: never printed, whatever it is.
_KEYLIKE = re.compile(r"[A-Za-z0-9._~+/=-]{24,}")

SYSTEM_TEXT = "{tag} You answer questions about the numbered sources below. Use only the sources."
QUESTION_TEXT = (
    "Question: Which step of the procedure comes first, and what must the operator check "
    "afterwards? Answer in full sentences."
)
REWRITE_QUESTION = "And what must the inspector record after that?"
CALIBRATION_TAG = "Benchmark calibration."

AUTH_HINT = (
    "the server wants an API key: run this tool with the same POLDER_DATA_DIR as run-all "
    "(it reads run-all's run file), run it as an account that may read the key file of the "
    "installed inference tiers, or set POLDER_LLAMA_API_KEY"
)
REMOTE_AUTH_HINT = "the server wants a key, and this tool never sends a key to a remote server"


class UsageError(argparse.ArgumentTypeError):
    """A wrong option or URL; exit code 2."""


class BenchError(Exception):
    """A request failed or an answer cannot be used. The message is ASCII and holds no key."""

    def __init__(
        self, message: str, *, status: int | None = None, exit_code: int = EXIT_FAILED
    ) -> None:
        super().__init__(message)
        self.status = status
        self.exit_code = exit_code


# --- text helpers --------------------------------------------------------------------------------


def _ascii(text: str) -> str:
    """``text`` on one line, printable ASCII only (PowerShell 5.1 prints no other safely)."""
    flat = re.sub(r"\s+", " ", text)
    return re.sub(r"[^\x20-\x7e]", "?", flat).strip()


def _label(text: str, limit: int = MAX_LABEL) -> str:
    """A short ASCII label for a value the server or the machine reported."""
    return _ascii(text)[:limit]


def _scrub(text: str, secret_values: Iterable[str] = (), limit: int = MAX_ERROR_TEXT) -> str:
    """Server text that is safe to show: no key, one ASCII line, at most ``limit`` characters.

    The key is removed before the text is cut, so no piece of it survives at the cut. Any long
    key-like run goes too, in case the server echoes the key in another shape.
    """
    for value in secret_values:
        if value:
            text = text.replace(value, "[key]")
    text = _KEYLIKE.sub("[redacted]", _ascii(text))
    return text[:limit]


def model_name(model_path: str) -> str:
    """The file name of a model path, never the folders (they hold user names)."""
    windows = "\\" in model_path
    name = (PureWindowsPath if windows else PurePath)(model_path).name
    return _label(name) or UNKNOWN


def _yaml_text(value: str) -> str:
    """A YAML double-quoted scalar (JSON strings are valid YAML)."""
    return json.dumps(value)


# --- the options ---------------------------------------------------------------------------------


def parse_sizes(text: str) -> tuple[int, ...]:
    """``"1000,100,100"`` -> ``(100, 1000)``: whole numbers above zero, no repeats, sorted."""
    values: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part.isascii() or not part.isdigit():
            raise UsageError(f"--sizes takes whole numbers separated by commas, not {part!r}")
        number = int(part)
        if not 1 <= number <= MAX_SIZE_TOKENS:
            raise UsageError(f"--sizes: {number} is not between 1 and {MAX_SIZE_TOKENS}")
        values.add(number)
    if len(values) > MAX_SIZES:
        raise UsageError(f"--sizes: at most {MAX_SIZES} sizes")
    return tuple(sorted(values))


def _bounded_int(name: str, low: int, high: int) -> Callable[[str], int]:
    def parse(text: str) -> int:
        try:
            number = int(text)
        except ValueError:
            raise UsageError(f"{name} takes a whole number, not {text!r}") from None
        if not low <= number <= high:
            raise UsageError(f"{name} must be between {low} and {high}")
        return number

    return parse


def _seconds(name: str) -> Callable[[str], float]:
    def parse(text: str) -> float:
        try:
            seconds = float(text)
        except ValueError:
            raise UsageError(f"{name} takes a number of seconds, not {text!r}") from None
        if not 0 < seconds <= MAX_TIMEOUT_S or not math.isfinite(seconds):
            raise UsageError(f"{name} must be above 0 and at most {MAX_TIMEOUT_S:g} seconds")
        return seconds

    return parse


def _margin(text: str) -> float:
    try:
        share = float(text)
    except ValueError:
        raise UsageError(f"--margin takes a share such as 0.1, not {text!r}") from None
    if not 0 <= share < 1:
        raise UsageError("--margin must be at least 0 and below 1")
    return share


def _profile_arg(text: str) -> str:
    if PROFILE_ID.fullmatch(text) is None:
        raise UsageError("--profile takes a profile id such as amd-unified-64gb")
    return text


def _label_arg(text: str) -> str:
    if LABEL.fullmatch(text) is None:
        raise UsageError(
            "--label takes a short name such as spec-ngram-mod (letters, digits, ._=+-)"
        )
    return text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Measure prompt speed, generation speed, and time to first token of the local "
            "llama-server per prompt size, and print a block for a profile's `measured:`."
        ),
        epilog=(
            "Exit codes: 0 done; 1 a request failed (no block is printed); 2 wrong usage; "
            "3 the server is unreachable, loading, or wants a key; 130 interrupted."
        ),
    )
    parser.add_argument(
        "--url",
        default="",
        help=(
            "Base URL of the llama-server (default: http://127.0.0.1:<services.inference.port> "
            "of tools/run-all.<profile>.yaml, else tools/run-all.yaml)."
        ),
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="Allow a server that is not on loopback. No API key is sent to it.",
    )
    parser.add_argument(
        "--sizes",
        type=parse_sizes,
        default=DEFAULT_SIZES,
        help=(
            "Comma-separated prompt sizes in tokens (default: "
            f"{','.join(str(size) for size in DEFAULT_SIZES)})."
        ),
    )
    parser.add_argument(
        "--repeats",
        type=_bounded_int("--repeats", 1, MAX_REPEATS),
        default=None,
        help=(
            f"Requests per size; the median counts (default: {DEFAULT_REPEATS}). With "
            f"--alternate: turns per conversation. With --parallel: rounds (default: 1). With "
            f"--rewrite: requests (default: {DEFAULT_REWRITE_REPEATS})."
        ),
    )
    parser.add_argument(
        "--output-tokens",
        type=_bounded_int("--output-tokens", 1, MAX_OUTPUT_TOKENS),
        default=DEFAULT_OUTPUT_TOKENS,
        help=(
            f"Tokens to generate per request (default: {DEFAULT_OUTPUT_TOKENS}; 512 is closer "
            "to a real answer and takes longer)."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=_seconds("--timeout"),
        default=DEFAULT_TIMEOUT_S,
        help=f"Seconds one request may take (default: {DEFAULT_TIMEOUT_S:g}).",
    )
    parser.add_argument(
        "--profile",
        type=_profile_arg,
        default=None,
        help=(
            "Profile id to write in the block (default: the run file of run-all, then "
            "POLDER_PROFILE, then the recorded choice)."
        ),
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--parallel",
        type=_bounded_int("--parallel", 2, MAX_PARALLEL),
        default=None,
        metavar="N",
        help=(
            "Send N answers at the same time, each with a prompt of the first --sizes value, "
            "and report each one (#464). Example: --parallel 2 --sizes 12000 --output-tokens 1536."
        ),
    )
    mode.add_argument(
        "--prefix-reuse",
        action="store_true",
        help=(
            "Per repeat, two questions behind the same system prompt of the first --sizes value, "
            "prompt cache on: time to first token cold and warm (#434)."
        ),
    )
    mode.add_argument(
        "--alternate",
        action="store_true",
        help=(
            "Conversations that take turns, one more than the server has slots, prompt cache on: "
            "per turn the time to first token and the tokens reused (#512). They start with the "
            "--sizes values in turn and grow by a question and an answer per turn."
        ),
    )
    mode.add_argument(
        "--rewrite",
        action="store_true",
        help=(
            "With --fusion-url: send follow-up questions to POST /rewrite one after the other and "
            "report the wait at p50 and p95 and the timeouts (#433)."
        ),
    )
    parser.add_argument(
        "--conversations",
        type=_bounded_int("--conversations", 2, MAX_CONVERSATIONS),
        default=None,
        metavar="N",
        help=(
            "With --alternate: this many conversations (default: the slots of the server plus "
            "one). There is no verdict unless there are more than slots."
        ),
    )
    parser.add_argument(
        "--fusion-url",
        default="",
        help=(
            "Base URL of the fusion service (for example http://127.0.0.1:8001). With --parallel "
            "or --rewrite, measure fusion instead of the inference server."
        ),
    )
    parser.add_argument(
        "--rewrite-timeout-ms",
        type=_bounded_int("--rewrite-timeout-ms", MIN_REWRITE_TIMEOUT_MS, MAX_REWRITE_TIMEOUT_MS),
        default=None,
        help=(
            "With --rewrite: the time /rewrite may take, as threads.followupRewrite.timeoutMs "
            f"(default: {DEFAULT_REWRITE_TIMEOUT_MS})."
        ),
    )
    parser.add_argument(
        "--max-wait-s",
        type=_seconds("--max-wait-s"),
        default=None,
        help=(
            "With --rewrite: the verdict passes when the p95 wait is at most this many seconds "
            f"(default: {DEFAULT_MAX_WAIT_S:g})."
        ),
    )
    parser.add_argument(
        "--json",
        type=Path,
        default=None,
        metavar="FILE",
        help="With --parallel or --alternate: store the numbers of this run for --compare.",
    )
    parser.add_argument(
        "--compare",
        type=Path,
        default=None,
        metavar="FILE",
        help=(
            "With --parallel or --alternate: compare with the --json file of an earlier run with "
            "the same options, and print a verdict on the setting of this run."
        ),
    )
    parser.add_argument(
        "--margin",
        type=_margin,
        default=DEFAULT_MARGIN,
        help=f"With --compare: a smaller share is no difference (default: {DEFAULT_MARGIN:g}).",
    )
    parser.add_argument(
        "--label",
        type=_label_arg,
        default=None,
        help=(
            "Name of the server variant under test, shown in the output and the block (for "
            "example spec-ngram-mod after starting the server with --spec-type ngram-mod)."
        ),
    )
    return parser


def check_mode(args: argparse.Namespace) -> None:
    """Refuse options that do not go together, and fill in the --repeats of the mode."""
    if args.rewrite and not args.fusion_url:
        raise UsageError("--rewrite measures the fusion service; add --fusion-url")
    if args.fusion_url and not (args.parallel or args.rewrite):
        raise UsageError("--fusion-url needs --parallel N or --rewrite")
    if args.fusion_url and args.url:
        raise UsageError("--url names the inference server; it is not used with --fusion-url")
    if args.rewrite_timeout_ms is not None and not args.rewrite:
        raise UsageError("--rewrite-timeout-ms belongs to --rewrite")
    if args.max_wait_s is not None and not args.rewrite:
        raise UsageError("--max-wait-s belongs to --rewrite")
    if args.conversations is not None and not args.alternate:
        raise UsageError("--conversations belongs to --alternate")
    if (args.json or args.compare) and not (args.parallel or args.alternate):
        raise UsageError("--json and --compare need --parallel N or --alternate")
    if args.json and not args.json.parent.is_dir():
        raise UsageError("--json: the folder of the file does not exist")
    if args.repeats is None:
        args.repeats = (
            DEFAULT_REWRITE_REPEATS if args.rewrite else 1 if args.parallel else DEFAULT_REPEATS
        )
    if args.alternate and args.repeats < MIN_ALTERNATE_TURNS:
        raise UsageError(f"--alternate needs --repeats {MIN_ALTERNATE_TURNS} or more")


# --- where the server is -------------------------------------------------------------------------


def default_url(tools_dir: Path, profile_id: str) -> str | None:
    """``http://127.0.0.1:<port>`` from the inference service in the run-all inventory, else None.

    The inventory is ``run-all.<profile_id>.yaml`` when that file exists, else ``run-all.yaml``
    (as run-all itself chooses). Never raises: a missing or broken file gives None.
    """
    candidates: list[Path] = []
    if PROFILE_ID.fullmatch(profile_id):
        candidates.append(tools_dir / f"run-all.{profile_id}.yaml")
    candidates.append(tools_dir / RUN_ALL_FILE)
    path = next((candidate for candidate in candidates if candidate.is_file()), None)
    if path is None:
        return None
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        return None
    services = document.get("services") if isinstance(document, dict) else None
    service = services.get(INFERENCE_SERVICE) if isinstance(services, dict) else None
    port = service.get("port") if isinstance(service, dict) else None
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        return None
    return f"http://127.0.0.1:{port}"


def check_url(url: str, allow_remote: bool, option: str = "--url") -> str:
    """The normalized base URL, or UsageError. Nothing is connected to here.

    A URL on another machine needs ``allow_remote``. Credentials in a URL are refused: they
    would end up on screen.
    """
    text = url.strip()
    if "://" not in text:
        text = f"http://{text}"
    try:
        parts = urllib.parse.urlsplit(text)
        host = parts.hostname
        _ = parts.port
        if host:
            host.encode("idna")  # the name the connection would use must be encodable
    except ValueError:  # UnicodeError (a label of more than 63 characters) is one
        raise UsageError(f"{option} is not a valid URL") from None
    if parts.scheme not in ("http", "https") or not host:
        raise UsageError(f"{option} must look like http://127.0.0.1:8005")
    if parts.username is not None or parts.password is not None:
        raise UsageError(f"{option} must not hold a user name or password")
    if not allow_remote and not is_loopback_url(text):
        raise UsageError(
            f"{_label(host)} is not a loopback address. Nothing was sent. Use --allow-remote to "
            "measure a server on another machine (no API key is sent to it)."
        )
    return f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}"


def resolve_profile_id(
    explicit: str, run_file_profile: str, env_profile: str, state_profile: str
) -> tuple[str, str]:
    """(profile id, where it came from); the first that is a valid id wins, else unknown."""
    for value, source in (
        (explicit, "--profile"),
        (run_file_profile, "run file"),
        (env_profile, "POLDER_PROFILE"),
        (state_profile, "recorded choice"),
    ):
        if PROFILE_ID.fullmatch(value.strip()):
            return value.strip(), source
    return UNKNOWN, "not recorded"


def _profile_inputs() -> tuple[str, str, str]:
    """The profile id of the run file, of POLDER_PROFILE, and of state.json (empty if none)."""
    from_run_file = from_state = ""
    try:
        info = read_run_file(run_file())
        from_run_file = info.profile if info is not None else ""
    except (ValueError, OSError):
        pass
    try:
        state = read_profile_state()
        from_state = state.profile_id if state is not None else ""
    except (ProfileError, ValueError, OSError):
        pass
    return from_run_file, active_profile_id() or "", from_state


# --- the server ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class ServerInfo:
    """What /props says about the server (``None`` or ``unknown`` where it says nothing)."""

    n_ctx: int | None
    model: str
    build: str
    #: How many requests the server works on at once, each with a prompt cache of its own.
    slots: int | None = None


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is a failed request: it is never followed, so no body or key goes elsewhere."""

    handler_order = 100  # before the default redirect handler

    def http_error_302(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _call_interruptibly[T](fn: Callable[[], T], deadline_s: float) -> T:
    """Run ``fn`` in a thread and wait in short steps, so Ctrl+C works on Windows too."""
    box: dict[str, Any] = {}

    def work() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # handed to the caller below
            box["error"] = exc

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    started = time.monotonic()
    while thread.is_alive():
        thread.join(POLL_S)
        if thread.is_alive() and time.monotonic() - started > deadline_s:
            raise TimeoutError
    if "error" in box:
        raise box["error"]
    value: T = box["value"]
    return value


def _sse_events(response: Any) -> Iterator[dict[str, Any]]:
    """The JSON objects of an event stream, each as soon as its line arrived, up to ``[DONE]``."""
    received = 0
    while line := response.readline(MAX_RESPONSE_BYTES):
        received += len(line)
        if received > MAX_STREAM_BYTES:
            raise BenchError(f"the stream is larger than {MAX_STREAM_BYTES} bytes")
        name, colon, data = line.decode("utf-8", errors="replace").strip().partition(":")
        if not colon or name not in ("data", "error"):  # an empty line or a comment
            continue
        if data.strip() == "[DONE]":
            return
        try:
            event = json.loads(data)
        except (ValueError, RecursionError):
            raise BenchError("an event of the stream is not JSON") from None
        if not isinstance(event, dict):
            continue
        # Older llama-server builds send a failure as an `error:` line.
        yield event if name == "data" else {"error": event}


@dataclass(frozen=True)
class StreamedAnswer:
    """A streamed answer of the llama-server, timed on this side of the connection."""

    #: The event that carried the server's `timings`; empty when none did.
    body: dict[str, Any]
    text: str
    #: From sending the request to the first text, and to the end of the answer.
    wall_ttft_s: float
    wall_total_s: float


@dataclass(frozen=True)
class FusionAnswer:
    """A streamed answer of the fusion service, which reports no timings of its own."""

    wall_ttft_s: float
    wall_total_s: float
    characters: int
    finish_reason: str

    @property
    def characters_per_s(self) -> float:
        """The writing speed after the first text; 0 when all of it came at once."""
        seconds = self.wall_total_s - self.wall_ttft_s
        return self.characters / seconds if seconds > 0 else 0.0


def _delta_text(event: dict[str, Any]) -> str:
    """The text a chat stream event adds, reasoning included; empty for a role or usage event."""
    choices = event.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices else None
    delta = choice.get("delta") if isinstance(choice, dict) else None
    if not isinstance(delta, dict):
        return ""
    parts = (delta.get("reasoning_content"), delta.get("content"))
    return "".join(part for part in parts if isinstance(part, str))


class _Server:
    """HTTP calls to one service, with the authorization headers kept inside.

    Every request goes through :func:`polder_sdk.net.direct_opener` (no proxy from the
    environment or the system, also for a remote server the operator allowed: a benchmark must
    not hand its traffic to a proxy) and a redirect is a failed request. Errors are
    :class:`BenchError` with a scrubbed message. No request or header is ever formatted into a
    message.
    """

    def __init__(
        self,
        base_url: str,
        timeout_s: float,
        opener: urllib.request.OpenerDirector | None = None,
        *,
        deadline: float | None = None,
        auth: Mapping[str, str] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout_s = timeout_s
        self._deadline = deadline
        self._auth = dict(auth or {})
        if opener is None:
            opener = direct_opener()
            opener.add_handler(_RefuseRedirect())
        self._opener = opener

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._base_url!r})"

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def sends_key(self) -> bool:
        return bool(self._auth)

    def _secrets(self) -> list[str]:
        values: list[str] = []
        for value in self._auth.values():
            values.extend((value, value.removeprefix("Bearer ")))
        return values

    def _fetch[T](
        self, request: urllib.request.Request, timeout_s: float, read: Callable[[Any], T]
    ) -> tuple[int, T | None, bytes]:
        """(status, what ``read`` made of a good answer, the body of a refusal)."""
        try:
            with self._opener.open(request, timeout=timeout_s) as response:
                return int(getattr(response, "status", 0)), read(response), b""
        except urllib.error.HTTPError as exc:  # the answer of a server that refused
            try:
                body = b"" if 300 <= exc.code < 400 else exc.read(MAX_ERROR_BYTES)
            finally:
                exc.close()
            return int(exc.code), None, body

    def _http_error(self, path: str, status: int, raw: bytes) -> BenchError:
        if 300 <= status < 400:
            return BenchError(
                f"{path}: the server answered with a redirect (HTTP {status}); it is not followed",
                status=status,
            )
        text = raw.decode("utf-8", errors="replace")
        try:
            document = json.loads(text)
            error = document.get("error") if isinstance(document, dict) else None
            message = error.get("message") if isinstance(error, dict) else error
            if isinstance(message, str):
                text = message
        except (ValueError, RecursionError):
            pass
        shown = _scrub(text, self._secrets())
        detail = f": {shown}" if shown else ""
        if status in (401, 403):
            hint = AUTH_HINT if is_loopback_url(self._base_url) else REMOTE_AUTH_HINT
            return BenchError(
                f"{path}: HTTP {status}{detail}; {hint}",
                status=status,
                exit_code=EXIT_UNREACHABLE,
            )
        if status == 503:
            return BenchError(
                f"{path}: HTTP 503{detail}; the model may still be loading, try again shortly",
                status=status,
                exit_code=EXIT_UNREACHABLE,
            )
        return BenchError(f"{path}: HTTP {status}{detail}", status=status)

    def _send[T](
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        read: Callable[[Any], T],
        timeout_s: float = 0.0,
    ) -> T:
        """One request; ``read`` turns the open response of a 2xx answer into the result."""
        timeout_s = timeout_s or self._timeout_s
        if self._deadline is not None:
            left = self._deadline - time.monotonic()
            if left <= 0:
                raise BenchError(f"{path}: the time limit was reached", exit_code=EXIT_FAILED)
            timeout_s = min(timeout_s, left)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(f"{self._base_url}{path}", data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        for name, value in self._auth.items():
            request.add_unredirected_header(name, value)
        health = path in ("/health", "/healthz")
        timed_out = BenchError(
            f"{path}: no answer within {timeout_s:g} seconds",
            exit_code=EXIT_UNREACHABLE if health else EXIT_FAILED,
        )
        try:
            status, result, raw = _call_interruptibly(
                lambda: self._fetch(request, timeout_s, read), timeout_s
            )
        except TimeoutError:
            raise timed_out from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise timed_out from None
            reason = _scrub(str(exc.reason), self._secrets())
            raise BenchError(
                f"cannot reach {_ascii(self._base_url)}: {reason}. Is the system running?",
                exit_code=EXIT_UNREACHABLE,
            ) from None
        except (OSError, http.client.HTTPException) as exc:
            raise BenchError(f"{path}: the connection failed ({type(exc).__name__})") from None
        if result is None or not 200 <= status < 300:
            raise self._http_error(path, status, raw)
        return result

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None, timeout_s: float = 0.0
    ) -> dict[str, Any]:
        """One request whose answer is a JSON object."""
        raw: bytes = self._send(
            method, path, body, lambda response: response.read(MAX_RESPONSE_BYTES + 1), timeout_s
        )
        if len(raw) > MAX_RESPONSE_BYTES:
            raise BenchError(f"{path}: the answer is larger than {MAX_RESPONSE_BYTES} bytes")
        try:
            document = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            raise BenchError(f"{path}: the answer is not JSON") from None
        if not isinstance(document, dict):
            raise BenchError(f"{path}: the answer is not a JSON object")
        return document

    def _stream_error(self, path: str, error: Any) -> BenchError:
        """The failure a server reported inside a stream that had started."""
        message = error.get("message") if isinstance(error, dict) else error
        shown = _scrub(message, self._secrets()) if isinstance(message, str) else ""
        return BenchError(f"{path}: {shown or 'the server reported an error'}")


class LlamaServer(_Server):
    """The few llama-server calls the benchmark needs.

    For a loopback URL every request carries the key of :func:`polder_sdk.net.llama_auth_headers`
    as an unredirected header; a remote server never gets one.
    """

    def __init__(
        self,
        base_url: str,
        timeout_s: float,
        opener: urllib.request.OpenerDirector | None = None,
        *,
        deadline: float | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        """``deadline`` (``time.monotonic()``): no request waits past it (the setup test, #313).
        ``environ`` is where the API key is looked up (default: the process environment)."""
        auth = llama_auth_headers(base_url.rstrip("/"), environ)
        super().__init__(base_url, timeout_s, opener, deadline=deadline, auth=auth)

    def health(self) -> None:
        """Raise BenchError (exit 3) unless GET /health says the server is ready."""
        self._request("GET", "/health", timeout_s=min(HEALTH_TIMEOUT_S, self._timeout_s))

    def props(self) -> ServerInfo:
        """Context size, model file name, and build of the server (``unknown`` if not told)."""
        try:
            document = self._request("GET", "/props")
        except BenchError as exc:
            if exc.status in (404, 501):
                return ServerInfo(None, UNKNOWN, UNKNOWN)
            raise
        settings = document.get("default_generation_settings")
        n_ctx = settings.get("n_ctx") if isinstance(settings, dict) else None
        if isinstance(n_ctx, bool) or not isinstance(n_ctx, int) or n_ctx <= 0:
            n_ctx = None
        slots = document.get("total_slots")
        if isinstance(slots, bool) or not isinstance(slots, int) or slots <= 0:
            slots = None
        path = document.get("model_path")
        build = document.get("build_info")
        return ServerInfo(
            n_ctx=n_ctx,
            model=model_name(path) if isinstance(path, str) else UNKNOWN,
            build=(_label(build) or UNKNOWN) if isinstance(build, str) else UNKNOWN,
            slots=slots,
        )

    def tokenize(self, text: str) -> int:
        """How many tokens the server's tokenizer makes of ``text``."""
        tokens = self._request("POST", "/tokenize", {"content": text}).get("tokens")
        if not isinstance(tokens, list):
            raise BenchError("/tokenize: the answer has no list of tokens")
        return len(tokens)

    def chat(
        self, messages: list[dict[str, str]], max_tokens: int, *, cache_prompt: bool = False
    ) -> dict[str, Any]:
        """One non-streaming chat request with a fixed answer length (prompt cache off)."""
        return self._request(
            "POST",
            "/v1/chat/completions",
            chat_body(messages, max_tokens, cache_prompt=cache_prompt),
        )

    def chat_stream(
        self, messages: list[dict[str, str]], max_tokens: int, *, cache_prompt: bool = False
    ) -> StreamedAnswer:
        """The same request as :meth:`chat`, streamed and timed on this side.

        The clock starts before the request is sent, so the time to the first text holds the wait
        for a free slot, which the server's `timings` leave out (#482).
        """
        path = "/v1/chat/completions"
        body = chat_body(messages, max_tokens, cache_prompt=cache_prompt, stream=True)
        started = time.perf_counter()

        def read(response: Any) -> StreamedAnswer:
            first: float | None = None
            parts: list[str] = []
            timed: dict[str, Any] = {}
            for event in _sse_events(response):
                if event.get("error"):
                    raise self._stream_error(path, event["error"])
                if text := _delta_text(event):
                    first = time.perf_counter() if first is None else first
                    parts.append(text)
                if isinstance(event.get("timings"), dict):  # the last event carries them
                    timed = event
            ended = time.perf_counter()
            if first is None:
                raise BenchError(f"{path}: the stream held no text")
            return StreamedAnswer(timed, "".join(parts), first - started, ended - started)

        return self._send("POST", path, body, read)


class FusionServer(_Server):
    """The fusion calls that --fusion-url measures. No key is ever sent: fusion takes none."""

    def health(self) -> None:
        """Raise BenchError (exit 3) unless fusion runs and reaches its inference server."""
        timeout_s = min(HEALTH_TIMEOUT_S, self._timeout_s)
        if self._request("GET", "/healthz", timeout_s=timeout_s).get("status") != "ok":
            raise BenchError(
                "/healthz: fusion runs, but its inference server does not answer",
                exit_code=EXIT_UNREACHABLE,
            )

    def synthesize_stream(self, question: str, snippets: list[dict[str, Any]]) -> FusionAnswer:
        """One streamed answer, timed from before the request is sent."""
        path = "/synthesize/stream"
        started = time.perf_counter()

        def read(response: Any) -> FusionAnswer:
            first: float | None = None
            characters = 0
            for event in _sse_events(response):
                kind = event.get("type")
                if kind == "error":
                    raise self._stream_error(path, event)
                if kind == "token" and event.get("text"):
                    first = time.perf_counter() if first is None else first
                    characters += len(str(event["text"]))
                if kind == "done" and first is not None:
                    return FusionAnswer(
                        first - started,
                        time.perf_counter() - started,
                        characters,
                        _label(str(event.get("finishReason") or UNKNOWN)),
                    )
            raise BenchError(f"{path}: the stream ended without a complete answer")

        return self._send("POST", path, {"question": question, "snippets": snippets}, read)

    def rewrite(self, question: str, turns: list[dict[str, str]], timeout_ms: int) -> str | None:
        """The standalone search query for a follow-up; None when the model gave none."""
        body = {"question": question, "turns": turns, "timeoutMs": timeout_ms}
        query = self._request("POST", "/rewrite", body).get("query")
        return query if isinstance(query, str) and query.strip() else None


def chat_body(
    messages: list[dict[str, str]],
    max_tokens: int,
    *,
    cache_prompt: bool = False,
    stream: bool = False,
) -> dict[str, Any]:
    """The request body: llama.cpp's extras set the prompt cache and turn the early stop off."""
    return {
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0,
        "stream": stream,
        "cache_prompt": cache_prompt,
        "ignore_eos": True,
    }


# --- the synthetic prompt ------------------------------------------------------------------------


def passage(index: int) -> str:
    """One numbered synthetic 'retrieved source' of about 40 tokens."""
    return (
        f"Source {index}: The operator opens the settings screen and selects option {index} "
        f"for step {index} of the procedure. Afterwards the inspector records the result of "
        f"check {index} in the logbook and signs the page."
    )


def build_messages(n_passages: int, tag: str) -> list[dict[str, str]]:
    """A system message that starts with ``tag`` and a user message with the passages."""
    sources = "\n\n".join(passage(i) for i in range(1, n_passages + 1))
    user = f"{sources}\n\n{QUESTION_TEXT}" if sources else QUESTION_TEXT
    return [
        {"role": "system", "content": SYSTEM_TEXT.format(tag=tag)},
        {"role": "user", "content": user},
    ]


def messages_text(messages: list[dict[str, str]]) -> str:
    return "\n\n".join(message["content"] for message in messages)


@dataclass(frozen=True)
class Calibration:
    """Token counts of the synthetic prompt: per passage, of the frame, and of the template."""

    per_passage: float
    frame: int
    overhead: int = 0

    def estimate(self, n_passages: int) -> int:
        """The prompt tokens the server counts for ``n_passages`` passages."""
        return self.overhead + self.frame + round(n_passages * self.per_passage)

    def passages_for(self, size: int) -> int:
        """The number of passages whose prompt is closest to ``size`` tokens (at least one)."""
        wanted = round((size - self.overhead - self.frame) / self.per_passage)
        return min(max(1, wanted), MAX_SIZE_TOKENS // int(MIN_TOKENS_PER_PASSAGE))


def calibrate(server: LlamaServer) -> Calibration:
    """Tokenize an empty frame and a sample, so a size can be turned into a passage count."""
    frame = server.tokenize(messages_text(build_messages(0, CALIBRATION_TAG)))
    sample = server.tokenize(messages_text(build_messages(CALIBRATION_PASSAGES, CALIBRATION_TAG)))
    if sample <= frame:
        raise BenchError("/tokenize: the sample text did not give more tokens than the frame")
    per_passage = (sample - frame) / CALIBRATION_PASSAGES
    if not MIN_TOKENS_PER_PASSAGE <= per_passage <= MAX_TOKENS_PER_PASSAGE:
        raise BenchError(
            f"/tokenize: one passage counts as {per_passage:.2f} tokens; "
            "that is not believed (a passage is a few dozen tokens)"
        )
    return Calibration(per_passage=per_passage, frame=frame)


def with_template_overhead(calibration: Calibration, warmup_prompt_n: int) -> Calibration:
    """``calibration`` plus the tokens the chat template added in the warm-up request."""
    expected = calibration.estimate(WARMUP_PASSAGES)
    return dataclasses.replace(calibration, overhead=max(0, warmup_prompt_n - expected))


# --- the plan ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Planned:
    size: int
    n_passages: int


@dataclass(frozen=True)
class Skipped:
    size: int
    needed: int
    n_ctx: int

    @property
    def reason(self) -> str:
        return f"needs ~{self.needed} tokens, server context is {self.n_ctx}"


def plan(
    sizes: Sequence[int], calibration: Calibration, n_ctx: int | None, output_tokens: int
) -> list[Planned | Skipped]:
    """Per size: the passages to send, or a skip when prompt and answer do not fit the context.

    An unknown context skips nothing; the server then answers an oversized prompt with an error.
    """
    steps: list[Planned | Skipped] = []
    for size in sizes:
        n_passages = calibration.passages_for(size)
        prompt = calibration.estimate(n_passages)
        needed = prompt + math.ceil(prompt * CONTEXT_MARGIN) + output_tokens
        if n_ctx is not None and needed > n_ctx:
            steps.append(Skipped(size=size, needed=needed, n_ctx=n_ctx))
        else:
            steps.append(Planned(size=size, n_passages=n_passages))
    return steps


# --- one measurement -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Measurement:
    """What the server reported for one request."""

    prompt_n: int
    prompt_per_s: float
    gen_n: int
    gen_per_s: float
    ttft_s: float
    cache_n: int


def _number(timings: dict[str, Any], key: str, *, positive: bool = False) -> float:
    value = timings.get(key)
    try:
        ok = (
            isinstance(value, int | float)
            and not isinstance(value, bool)
            and math.isfinite(value)
            and (value > 0 if positive else value >= 0)
        )
    except OverflowError:  # a JSON integer too large for a float
        ok = False
    if not ok:
        raise BenchError(
            f"the server's timings.{key} is missing or not a usable number; this llama-server "
            "may not report timings (no benchmark without them)"
        )
    assert isinstance(value, int | float)
    return float(value)


def parse_timings(body: dict[str, Any]) -> Measurement:
    """The server's own timings of one chat answer; BenchError when they are not usable."""
    timings = body.get("timings")
    if not isinstance(timings, dict):
        raise BenchError(
            "the answer has no `timings`; this llama-server does not report them "
            "(no benchmark without them)"
        )
    prompt_ms = _number(timings, "prompt_ms")
    token_ms = _number(timings, "predicted_per_token_ms")
    # Older builds send no cache_n; `null` is treated the same way.
    cache = _number(timings, "cache_n") if timings.get("cache_n") is not None else 0.0
    return Measurement(
        prompt_n=int(_number(timings, "prompt_n", positive=True)),
        prompt_per_s=_number(timings, "prompt_per_second", positive=True),
        gen_n=int(_number(timings, "predicted_n", positive=True)),
        gen_per_s=_number(timings, "predicted_per_second", positive=True),
        ttft_s=(prompt_ms + token_ms) / 1000.0,
        cache_n=int(cache),
    )


@dataclass(frozen=True)
class SizeResult:
    """The median of the repeats of one size, and what looked wrong about them."""

    target: int
    prompt_tokens: int
    prompt_per_s: float
    gen_per_s: float
    ttft_s: float
    short_generation: bool
    cache_hit: bool

    @property
    def note(self) -> str:
        notes = []
        if self.short_generation:
            notes.append("short generation")
        if self.cache_hit:
            notes.append("prompt cache used")
        return "; ".join(notes)


def summarize(target: int, runs: Sequence[Measurement], output_tokens: int) -> SizeResult:
    """Medians of ``runs``; flags a run that wrote fewer tokens than asked or reused the cache."""
    return SizeResult(
        target=target,
        prompt_tokens=round(statistics.median(run.prompt_n for run in runs)),
        prompt_per_s=statistics.median(run.prompt_per_s for run in runs),
        gen_per_s=statistics.median(run.gen_per_s for run in runs),
        ttft_s=statistics.median(run.ttft_s for run in runs),
        short_generation=any(run.gen_n < output_tokens for run in runs),
        cache_hit=any(run.cache_n > CACHE_HIT_SHARE * (run.prompt_n + run.cache_n) for run in runs),
    )


def measure(
    server: LlamaServer,
    steps: Sequence[Planned],
    repeats: int,
    output_tokens: int,
    run_id: str,
) -> list[SizeResult]:
    """Run every planned size ``repeats`` times; the first failed request raises BenchError."""
    results: list[SizeResult] = []
    for step in steps:
        runs: list[Measurement] = []
        for repeat in range(1, repeats + 1):
            tag = f"Benchmark {run_id} size {step.size} repeat {repeat}."
            run = parse_timings(server.chat(build_messages(step.n_passages, tag), output_tokens))
            runs.append(run)
            print(
                f"  size {step.size} repeat {repeat}/{repeats}: {run.prompt_n} prompt tokens "
                f"at {run.prompt_per_s:.1f} tok/s, {run.gen_n} generated at "
                f"{run.gen_per_s:.1f} tok/s",
                flush=True,
            )
        results.append(summarize(step.size, runs, output_tokens))
    return results


# --- --json and --compare: one setting against another (#512, #529) ------------------------------


@dataclass(frozen=True)
class SavedRun:
    """The numbers of one run that a run with another server setting is compared with."""

    mode: str
    label: str
    #: The options and the server that must be equal for a fair comparison.
    settings: dict[str, Any]
    #: Name of each compared time, and its seconds.
    times: dict[str, float]
    measured_at: str = ""

    @property
    def name(self) -> str:
        return self.label or "the earlier run"


def save_run(path: Path, run: SavedRun) -> None:
    document = {"format": SAVED_FORMAT, **dataclasses.asdict(run)}
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


def load_run(path: Path) -> SavedRun:
    """The run in ``path``; UsageError when it is not a file that --json wrote."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        raise UsageError("--compare: cannot read the file, or it is not JSON") from None
    if not isinstance(document, dict) or document.get("format") != SAVED_FORMAT:
        raise UsageError("--compare: not a file that --json of this tool wrote")
    times, settings = document.get("times"), document.get("settings")
    if (
        not isinstance(settings, dict)
        or not isinstance(times, dict)
        or not times
        or not all(
            isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
            for value in times.values()
        )
    ):
        raise UsageError("--compare: the file holds no usable numbers")
    return SavedRun(
        mode=str(document.get("mode")),
        label=_label(str(document.get("label") or "")),
        settings=settings,
        times={str(name): float(value) for name, value in times.items()},
        measured_at=_label(str(document.get("measured_at") or "")),
    )


def check_comparable(mode: str, settings: Mapping[str, Any], earlier: SavedRun | None) -> None:
    """Refuse, before anything is measured, a comparison of two different measurements."""
    if earlier is None:
        return
    if earlier.mode != mode:
        raise UsageError(f"--compare: that file is of another mode ({_label(earlier.mode)})")
    if UNKNOWN in (settings.get("model"), earlier.settings.get("model")):
        raise UsageError("--compare: the model of this run or of that one is not known")
    names = sorted({*settings, *earlier.settings})
    changed = [name for name in names if settings.get(name) != earlier.settings.get(name)]
    if changed:
        raise UsageError(f"--compare: that run had another {_label(', '.join(changed))}")


def slower(now: float, before: float, margin: float) -> bool:
    """Whether ``now`` is longer than ``before`` by more than the noise."""
    return now - before > max(margin * before, NOISE_S)


def format_comparison(run: SavedRun, earlier: SavedRun, margin: float) -> list[str]:
    """Each time in both runs, and the verdict on the setting of this run. ASCII only.

    --alternate asks whether a setting that takes less memory costs time, so as fast is enough.
    --parallel asks whether more answers at once help, so the longest wait for the first text must
    get shorter and nothing else longer.
    """
    lines = [f"  compared with {earlier.name} ({earlier.measured_at or 'no date'}):"]
    width = max(len(name) for name in run.times)
    for name, now in run.times.items():
        before = earlier.times.get(name)
        if before is None:
            raise UsageError("--compare: the file lacks a number of this mode")
        change = f" ({(now / before - 1) * 100:+.0f}%)" if before > 0 else ""
        lines.append(f"    {name:<{width}}  {before:.2f} s -> {now:.2f} s{change}")
    label = run.label or "this run"
    longer = [name for name, now in run.times.items() if slower(now, earlier.times[name], margin)]
    if longer:
        verdict = f"NOT BETTER: {label} takes longer than {earlier.name} ({'; '.join(longer)})"
    elif run.mode == MODE_ALTERNATE:
        verdict = f"AS FAST: {label} costs no time against {earlier.name}"
    elif slower(earlier.times[LONGEST_WAIT], run.times[LONGEST_WAIT], margin):
        verdict = f"BETTER: {label} has a shorter longest wait than {earlier.name}"
    else:
        verdict = f"NOT BETTER: {label} makes no difference against {earlier.name}"
    lines.append(f"  verdict: {verdict}")
    return lines


def finish_comparison(
    args: argparse.Namespace,
    mode: str,
    settings: dict[str, Any],
    times: dict[str, float],
    earlier: SavedRun | None,
    *,
    no_verdict: str = "",
) -> None:
    """Store this run for --json, and print the comparison for --compare.

    ``no_verdict``: why the times say nothing about the setting; it replaces the verdict.
    """
    now = datetime.now().astimezone().isoformat(timespec="minutes")
    run = SavedRun(mode, args.label, settings, times, now)
    if args.json:
        save_run(args.json, run)
        print()
        print("  numbers stored for --compare")
    if earlier is not None:
        print()
        lines = format_comparison(run, earlier, args.margin)
        if no_verdict:
            lines[-1] = f"  verdict: NONE: {no_verdict}"
        for line in lines:
            print(line)


MODE_PARALLEL = "parallel"
MODE_FUSION_PARALLEL = "fusion-parallel"
MODE_ALTERNATE = "alternate"
LONGEST_WAIT = "longest wait for the first text"
LAST_ANSWER = "until the last answer is complete"
AVERAGE_ANSWER = "until an answer is complete, on average"
LATER_TURN = "wait for the first text, median of the later turns"


def parallel_times(rounds: Sequence[Sequence[tuple[float, float]]]) -> dict[str, float]:
    """The compared times, medians over the rounds, from (first text, total) of every answer."""
    return {
        LONGEST_WAIT: statistics.median(max(first for first, _ in r) for r in rounds),
        LAST_ANSWER: statistics.median(max(total for _, total in r) for r in rounds),
        AVERAGE_ANSWER: statistics.median(statistics.mean(t for _, t in r) for r in rounds),
    }


# --- --parallel: concurrent answers (#464) -------------------------------------------------------


@dataclass(frozen=True)
class ParallelResult:
    """One of the concurrent answers: its measurement, or the error that ended it."""

    index: int
    run: Measurement | None
    error: str
    output_tokens: int
    #: Timed on this side, from sending the request: the wait for a free slot is in both.
    wall_ttft_s: float = 0.0
    wall_total_s: float = 0.0

    @property
    def status(self) -> str:
        if self.run is None:
            return "failed"
        if self.run.gen_n < self.output_tokens:
            return "cut short"
        return "ok"


def at_once[R](count: int, call: Callable[[int], R]) -> list[R | str]:
    """``call(0)`` to ``call(count - 1)`` at the same moment; a failed one gives its error text."""
    results: list[R | str] = ["the request did not finish"] * count
    start = threading.Barrier(count)

    def one(index: int) -> None:
        try:
            start.wait()
            results[index] = call(index)
        except (BenchError, threading.BrokenBarrierError) as exc:
            results[index] = _ascii(str(exc)) or type(exc).__name__

    threads = [threading.Thread(target=one, args=(i,), daemon=True) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def measure_parallel(
    server: LlamaServer,
    n_passages: int,
    concurrent: int,
    output_tokens: int,
    run_id: str,
) -> list[ParallelResult]:
    """Send ``concurrent`` answers at once and wait for all; an error is kept, not raised."""

    def one(index: int) -> ParallelResult:
        tag = f"Benchmark {run_id} parallel {index}."
        answer = server.chat_stream(build_messages(n_passages, tag), output_tokens)
        return ParallelResult(
            index + 1,
            parse_timings(answer.body),
            "",
            output_tokens,
            wall_ttft_s=answer.wall_ttft_s,
            wall_total_s=answer.wall_total_s,
        )

    return [
        ParallelResult(index, None, result, output_tokens) if isinstance(result, str) else result
        for index, result in enumerate(at_once(concurrent, one), start=1)
    ]


def slot_wait(results: Sequence[ParallelResult]) -> str:
    """The longest time an answer stood in line for a slot (#482); empty when none ran."""
    waits = [(r.wall_ttft_s - r.run.ttft_s, r.index) for r in results if r.run is not None]
    if not waits:
        return ""
    wait, index = max(waits)
    return f"  longest wait for a slot: {max(0.0, wait):.2f} s (request {index})"


def format_parallel(results: Sequence[ParallelResult]) -> list[str]:
    """One row per concurrent answer, ASCII only; "wall" is the time on this side (#482)."""
    lines = ["  request  prompt_n  gen_n  gen tok/s  TTFT s  wall TTFT s  wall total s  status"]
    for r in results:
        if r.run is None:
            lines.append(
                f"  {r.index:>7}  {'-':>8}  {'-':>5}  {'-':>9}  {'-':>6}  {'-':>11}  {'-':>12}  "
                f"failed: {r.error}"
            )
            continue
        lines.append(
            f"  {r.index:>7}  {r.run.prompt_n:>8}  {r.run.gen_n:>5}  {r.run.gen_per_s:>9.1f}  "
            f"{r.run.ttft_s:>6.2f}  {r.wall_ttft_s:>11.2f}  {r.wall_total_s:>12.2f}  {r.status}"
        )
    return lines


def parallel_block(
    results: Sequence[ParallelResult], concurrent: int, target: int, label: str
) -> list[str]:
    """The `inference_parallel` block for ``measured:``, indented two spaces."""
    lines = [
        "  inference_parallel:",
        f"    concurrent: {concurrent}",
        f"    prompt_tokens_target: {target}",
    ]
    if len(results) > concurrent:
        lines.append(f"    rounds: {len(results) // concurrent}")
    if label:
        lines.append(f"    variant: {_yaml_text(label)}")
    lines.append("    results:")
    for r in results:
        if r.run is None:
            lines.append(f'      - {{ status: "failed", error: {_yaml_text(r.error)} }}')
        else:
            lines.append(
                f"      - {{ status: {_yaml_text(r.status)}, prompt_tokens: {r.run.prompt_n}, "
                f"generated_tokens: {r.run.gen_n}, "
                f"generation_tokens_per_s: {r.run.gen_per_s:.1f}, "
                f"time_to_first_token_s: {r.run.ttft_s:.2f}, "
                f"wall_time_to_first_token_s: {r.wall_ttft_s:.2f}, "
                f"wall_total_s: {r.wall_total_s:.2f} }}"
            )
    return lines


# --- --prefix-reuse: the same system prompt twice (#434) -----------------------------------------


def prefix_messages(n_prefix_passages: int, tag: str, question: int) -> list[dict[str, str]]:
    """A long system prompt fixed by ``tag``, and a short user message that differs per question."""
    sources = "\n\n".join(passage(i) for i in range(1, n_prefix_passages + 1))
    system = (
        f"{SYSTEM_TEXT.format(tag=tag)}\n\n{sources}" if sources else SYSTEM_TEXT.format(tag=tag)
    )
    user = f"Question {question}: {passage(1000 + question)}\n\n{QUESTION_TEXT}"
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


@dataclass(frozen=True)
class PrefixResult:
    """Medians over the repeats: the first (cold) and the second (warm) question."""

    prompt_tokens: int
    cold_ttft_s: float
    warm_ttft_s: float
    warm_cache_n: int

    @property
    def gain(self) -> float:
        """The share of the cold time to the first token the warm question saves."""
        return 1.0 - self.warm_ttft_s / self.cold_ttft_s if self.cold_ttft_s > 0 else 0.0


def summarize_prefix(pairs: Sequence[tuple[Measurement, Measurement]]) -> PrefixResult:
    return PrefixResult(
        prompt_tokens=round(statistics.median(cold.prompt_n for cold, _ in pairs)),
        cold_ttft_s=statistics.median(cold.ttft_s for cold, _ in pairs),
        warm_ttft_s=statistics.median(warm.ttft_s for _, warm in pairs),
        warm_cache_n=round(statistics.median(warm.cache_n for _, warm in pairs)),
    )


def measure_prefix(
    server: LlamaServer, n_passages: int, repeats: int, output_tokens: int, run_id: str
) -> PrefixResult:
    """Per repeat a fresh system prompt, asked twice with the prompt cache on."""
    pairs: list[tuple[Measurement, Measurement]] = []
    for repeat in range(1, repeats + 1):
        tag = f"Benchmark {run_id} prefix repeat {repeat}."
        cold = parse_timings(
            server.chat(prefix_messages(n_passages, tag, 1), output_tokens, cache_prompt=True)
        )
        warm = parse_timings(
            server.chat(prefix_messages(n_passages, tag, 2), output_tokens, cache_prompt=True)
        )
        pairs.append((cold, warm))
        print(
            f"  repeat {repeat}/{repeats}: cold TTFT {cold.ttft_s:.2f} s, warm TTFT "
            f"{warm.ttft_s:.2f} s ({warm.cache_n} of {warm.prompt_n + warm.cache_n} tokens reused)",
            flush=True,
        )
    return summarize_prefix(pairs)


def prefix_block(result: PrefixResult, repeats: int, label: str) -> list[str]:
    """The `inference_prefix_reuse` block for ``measured:``, indented two spaces."""
    lines = ["  inference_prefix_reuse:"]
    if label:
        lines.append(f"    variant: {_yaml_text(label)}")
    lines.extend(
        [
            f"    prompt_tokens: {result.prompt_tokens}",
            f"    repeats: {repeats}",
            f"    cold_time_to_first_token_s: {result.cold_ttft_s:.2f}",
            f"    warm_time_to_first_token_s: {result.warm_ttft_s:.2f}",
            f"    warm_cached_tokens: {result.warm_cache_n}",
            f"    gain: {_yaml_text(f'{result.gain * 100:.0f}%')}",
        ]
    )
    return lines


# --- --alternate: conversations that take turns (#512) -------------------------------------------


@dataclass(frozen=True)
class AlternatingTurn:
    """One turn of one of the conversations."""

    conversation: str
    turn: int
    run: Measurement
    wall_ttft_s: float

    @property
    def prompt_tokens(self) -> int:
        """The whole prompt: what was read and what came from the cache."""
        return self.run.prompt_n + self.run.cache_n


def follow_up(conversation: int, turn: int) -> str:
    """The user message of a later turn; no two turns of a run have the same."""
    return f"Question {turn}: {passage(1000 * conversation + turn)}\n\n{QUESTION_TEXT}"


def conversation_growth(calibration: Calibration, turns: int, output_tokens: int) -> int:
    """The tokens a conversation adds to its first prompt: ``turns`` answers and their questions."""
    question = calibration.frame + calibration.overhead + math.ceil(calibration.per_passage)
    return turns * (output_tokens + question)


def cache_not_tested(conversations: int, slots: int | None) -> str:
    """Why --alternate says nothing about the memory for old prompts, or "" when it does (#512).

    With a slot per conversation, every prompt is still in its slot and that memory is not read.
    """
    if slots is None:
        return "the server does not say how many slots it has"
    if conversations <= slots:
        return (
            f"{conversations} conversations fit in {slots} slots, so no prompt had to come from "
            "outside its slot; use more --conversations"
        )
    return ""


def measure_alternating(
    server: LlamaServer, passages: Sequence[int], turns: int, output_tokens: int, run_id: str
) -> list[AlternatingTurn]:
    """A1, B1, C1, A2, B2, ...: every turn sends its whole conversation again, prompt cache on.

    The next prompt of a conversation then starts with all of its previous one. The server gives a
    prompt that matches no slot the slot that was used longest ago. With more conversations than
    slots that is always the slot of the conversation whose turn is next, so its prompt has to come
    from the memory outside the slots or be read again. The conversations share no first line, so
    nothing is reused across them.
    """
    chats = [build_messages(n, f"Benchmark {run_id} talk {i}.") for i, n in enumerate(passages, 1)]
    results: list[AlternatingTurn] = []
    for turn in range(1, turns + 1):
        for number, chat in enumerate(chats, start=1):
            if turn > 1:
                chat.append({"role": "user", "content": follow_up(number, turn)})
            answer = server.chat_stream(chat, output_tokens, cache_prompt=True)
            chat.append({"role": "assistant", "content": answer.text})
            result = AlternatingTurn(
                chr(ord("A") + number - 1), turn, parse_timings(answer.body), answer.wall_ttft_s
            )
            results.append(result)
            print(
                f"  turn {turn}/{turns} of {result.conversation}: {result.prompt_tokens} prompt "
                f"tokens, {result.run.cache_n} reused, TTFT {result.run.ttft_s:.2f} s, "
                f"wall TTFT {result.wall_ttft_s:.2f} s",
                flush=True,
            )
    return results


def alternating_block(
    results: Sequence[AlternatingTurn], label: str, slots: int | None
) -> list[str]:
    """The `inference_alternating` block for ``measured:``: medians, then every turn."""
    first = [r for r in results if r.turn == 1]
    later = [r for r in results if r.turn > 1]
    lines = ["  inference_alternating:"]
    if label:
        lines.append(f"    variant: {_yaml_text(label)}")
    lines.append(f"    conversations: {len(first)}")
    lines.append(f"    slots: {'null' if slots is None else slots}")
    lines.append(f"    turns: {max(r.turn for r in results)}")
    for name, group in (("first_turn", first), ("later_turns", later)):
        tokens = round(statistics.median(r.prompt_tokens for r in group))
        cached = round(statistics.median(r.run.cache_n for r in group))
        ttft = statistics.median(r.run.ttft_s for r in group)
        wall = statistics.median(r.wall_ttft_s for r in group)
        lines.append(
            f"    {name}: {{ prompt_tokens: {tokens}, cached_tokens: {cached}, "
            f"time_to_first_token_s: {ttft:.2f}, wall_time_to_first_token_s: {wall:.2f} }}"
        )
    lines.append("    results:")
    lines.extend(
        f"      - {{ conversation: {r.conversation}, turn: {r.turn}, "
        f"prompt_tokens: {r.prompt_tokens}, cached_tokens: {r.run.cache_n}, "
        f"time_to_first_token_s: {r.run.ttft_s:.2f}, "
        f"wall_time_to_first_token_s: {r.wall_ttft_s:.2f} }}"
        for r in results
    )
    return lines


# --- --fusion-url: whole answers and rewrites through fusion (#529, #433) ------------------------


def fusion_snippets(size: int, tag: str) -> list[dict[str, Any]]:
    """Synthetic snippets of about ``size`` tokens together, each starting with ``tag``."""
    n_passages = max(FUSION_SNIPPETS, round(size * CHARS_PER_TOKEN / len(passage(100))))
    return [
        {
            "id": f"bench-{number}",
            "source": "bench",
            "title": f"Synthetic source {number}",
            "url": f"https://example.invalid/bench/{number}",
            "score": round(1.0 - number / 100, 2),
            "text": "\n\n".join(
                [tag, *(passage(i) for i in range(number, n_passages + 1, FUSION_SNIPPETS))]
            ),
        }
        for number in range(1, FUSION_SNIPPETS + 1)
    ]


def measure_fusion_parallel(
    fusion: FusionServer, size: int, concurrent: int, run_id: str
) -> list[FusionAnswer | str]:
    """``concurrent`` questions to /synthesize/stream at once; a failed one gives its error."""

    def one(index: int) -> FusionAnswer:
        tag = f"Benchmark {run_id} parallel {index}."
        return fusion.synthesize_stream(QUESTION_TEXT, fusion_snippets(size, tag))

    return at_once(concurrent, one)


def format_fusion_parallel(results: Sequence[FusionAnswer | str]) -> list[str]:
    """One row per question, ASCII only."""
    lines = ["  request  wall TTFT s  wall total s  characters  char/s  finish"]
    for index, r in enumerate(results, start=1):
        if isinstance(r, str):
            lines.append(f"  {index:>7}  {'-':>11}  {'-':>12}  {'-':>10}  {'-':>6}  failed: {r}")
        else:
            lines.append(
                f"  {index:>7}  {r.wall_ttft_s:>11.2f}  {r.wall_total_s:>12.2f}  "
                f"{r.characters:>10}  {r.characters_per_s:>6.1f}  {r.finish_reason}"
            )
    return lines


def fusion_parallel_block(
    results: Sequence[FusionAnswer | str], concurrent: int, size: int, label: str
) -> list[str]:
    """The `fusion_parallel` block for ``measured:``, indented two spaces."""
    lines = [
        "  fusion_parallel:",
        f"    concurrent: {concurrent}",
        f"    snippet_tokens_target: {size}",
    ]
    if len(results) > concurrent:
        lines.append(f"    rounds: {len(results) // concurrent}")
    if label:
        lines.append(f"    variant: {_yaml_text(label)}")
    lines.append("    results:")
    for r in results:
        if isinstance(r, str):
            lines.append(f'      - {{ status: "failed", error: {_yaml_text(r)} }}')
        else:
            status = "cut short" if r.finish_reason == "length" else "ok"
            lines.append(
                f"      - {{ status: {_yaml_text(status)}, "
                f"wall_time_to_first_token_s: {r.wall_ttft_s:.2f}, "
                f"wall_total_s: {r.wall_total_s:.2f}, characters: {r.characters}, "
                f"characters_per_s: {r.characters_per_s:.1f} }}"
            )
    return lines


@dataclass(frozen=True)
class RewriteResult:
    """The outcomes of the /rewrite requests, and the waits of those the model worked on."""

    timeout_ms: int
    requests: int
    rewritten: int
    no_query: int
    timeouts: int
    busy: int
    #: The error of every other failure.
    errors: tuple[str, ...]
    #: Seconds per request that ended in a query, in none, or in the timeout. A busy or failed one
    #: returns at once and would only make the wait look short.
    waits: tuple[float, ...]

    def wait(self, share: float) -> float | None:
        """The nearest-rank percentile of the waits, or None without any."""
        if not self.waits:
            return None
        return sorted(self.waits)[max(1, math.ceil(share * len(self.waits))) - 1]


def rewrite_turns(run_id: str, index: int) -> list[dict[str, str]]:
    """Two earlier turns as the gateway sends them, different for every request."""
    return [
        {
            "question": f"What does option {number} of procedure {run_id} do?",
            "answer": " ".join(passage(number + i) for i in range(5))[:REWRITE_ANSWER_CHARS],
        }
        for number in (10 * index, 10 * index + 5)
    ]


def measure_rewrite(
    fusion: FusionServer, requests: int, timeout_ms: int, run_id: str
) -> RewriteResult:
    """``requests`` follow-up questions to /rewrite, one after the other.

    An answer after ``timeout_ms`` counts as a timeout: the gateway has stopped waiting by then.
    """
    counts = {"rewritten": 0, "no query": 0, "timeout": 0, "busy": 0}
    errors: list[str] = []
    waits: list[float] = []
    for index in range(1, requests + 1):
        started = time.perf_counter()
        try:
            query = fusion.rewrite(REWRITE_QUESTION, rewrite_turns(run_id, index), timeout_ms)
            outcome = "no query" if query is None else "rewritten"
        except BenchError as exc:
            if exc.status not in REWRITE_MISSES:
                errors.append(_ascii(str(exc)))
                print(f"  request {index}/{requests}: failed: {errors[-1]}", flush=True)
                continue
            outcome = "timeout" if exc.status == 504 else "busy"
        waited = time.perf_counter() - started
        if outcome != "busy" and waited * 1000 > timeout_ms:
            outcome = "timeout"
        counts[outcome] += 1
        if outcome != "busy":
            waits.append(waited)
        print(f"  request {index}/{requests}: {outcome} after {waited:.2f} s", flush=True)
    return RewriteResult(
        timeout_ms=timeout_ms,
        requests=requests,
        rewritten=counts["rewritten"],
        no_query=counts["no query"],
        timeouts=counts["timeout"],
        busy=counts["busy"],
        errors=tuple(errors),
        waits=tuple(waits),
    )


def rewrite_verdict(result: RewriteResult, max_wait_s: float) -> str:
    """Whether a follow-up waits at most ``max_wait_s`` for its rewrite, at p95 (#433)."""
    p95 = result.wait(0.95)
    if p95 is None or result.errors or result.busy:
        return "NONE: a request failed or fusion was busy; measure again on an idle system"
    if not result.rewritten:
        return "FAIL: not one question was rewritten in time"
    if result.rewritten < MIN_REWRITTEN_SHARE * result.requests:
        return f"FAIL: only {result.rewritten} of {result.requests} questions were rewritten"
    if p95 > max_wait_s:
        return f"FAIL: the p95 wait of {p95:.2f} s is above {max_wait_s:g} s"
    if len(result.waits) < MIN_REWRITE_WAITS:
        return (
            f"NONE: {len(result.waits)} requests are too few for a p95; "
            f"use --repeats {MIN_REWRITE_WAITS} or more"
        )
    return (
        f"PASS: the p95 wait of {p95:.2f} s is at most {max_wait_s:g} s "
        f"({result.rewritten} of {result.requests} questions rewritten)"
    )


def rewrite_block(result: RewriteResult, label: str) -> list[str]:
    """The `fusion_rewrite` block for ``measured:``, indented two spaces."""
    p50, p95 = result.wait(0.5), result.wait(0.95)
    lines = ["  fusion_rewrite:"]
    if label:
        lines.append(f"    variant: {_yaml_text(label)}")
    lines.extend(
        [
            f"    timeout_ms: {result.timeout_ms}",
            f"    requests: {result.requests}",
            f"    rewritten: {result.rewritten}",
            f"    no_query: {result.no_query}",
            f"    timeouts: {result.timeouts}",
            f"    busy: {result.busy}",
            f"    failed: {len(result.errors)}",
            f"    wait_p50_s: {'null' if p50 is None else f'{p50:.2f}'}",
            f"    wait_p95_s: {'null' if p95 is None else f'{p95:.2f}'}",
        ]
    )
    return lines


# --- the report ----------------------------------------------------------------------------------


def format_table(results: Sequence[SizeResult], skipped: Sequence[Skipped]) -> list[str]:
    """The table, ASCII only; a skipped size is a row with its reason."""
    lines = ["  target  prompt_n  prompt tok/s  gen tok/s  TTFT s  note"]
    rows: list[tuple[int, str]] = [
        (
            r.target,
            f"  {r.target:>6}  {r.prompt_tokens:>8}  {r.prompt_per_s:>12.1f}  "
            f"{r.gen_per_s:>9.1f}  {r.ttft_s:>6.2f}  {r.note}".rstrip(),
        )
        for r in results
    ]
    rows.extend(
        (s.size, f"  {s.size:>6}  {'-':>8}  {'-':>12}  {'-':>9}  {'-':>6}  skipped: {s.reason}")
        for s in skipped
    )
    lines.extend(text for _size, text in sorted(rows))
    return lines


@dataclass(frozen=True)
class Report:
    """Everything the block records."""

    day: str
    profile: str
    os: str
    hardware: str
    info: ServerInfo
    output_tokens: int
    repeats: int
    results: Sequence[SizeResult]
    skipped: Sequence[Skipped]
    label: str = ""


def format_measured_block(report: Report) -> list[str]:
    """The block for ``measured:`` of a profile, indented two spaces. Scalars are JSON strings."""
    info = report.info
    method = (
        f"/v1/chat/completions, temperature 0, cache_prompt false, ignore_eos, "
        f"{report.output_tokens} output tokens, median of {report.repeats} after 1 warm-up, "
        "server timings"
    )
    lines = [
        "  inference_by_prompt_size:",
        f"    date: {_yaml_text(report.day)}",
        f"    tool: {_yaml_text(TOOL_NAME)}",
        f"    profile: {_yaml_text(report.profile)}",
        f"    os: {_yaml_text(report.os)}",
        f"    hardware: {_yaml_text(report.hardware)}",
        f"    llama_cpp: {_yaml_text(info.build)}",
        f"    model: {_yaml_text(info.model)}",
        f"    ctx_size: {info.n_ctx if info.n_ctx is not None else 'null'}",
        f"    method: {_yaml_text(method)}",
    ]
    if report.label:
        lines.append(f"    variant: {_yaml_text(report.label)}")
    lines.append("    results:")
    for r in report.results:
        entry = (
            f"prompt_tokens: {r.prompt_tokens}, prompt_tokens_per_s: {r.prompt_per_s:.1f}, "
            f"generation_tokens_per_s: {r.gen_per_s:.1f}, time_to_first_token_s: {r.ttft_s:.2f}"
        )
        if r.note:
            entry += f", note: {_yaml_text(r.note)}"
        lines.append(f"      - {{ {entry} }}")
    if report.skipped:
        lines.append("    skipped:")
        lines.extend(
            f"      - {{ prompt_tokens: {s.size}, reason: {_yaml_text(s.reason)} }}"
            for s in report.skipped
        )
    else:
        lines.append("    skipped: []")
    return lines


def machine_facts() -> tuple[str, str]:
    """(operating system, processor) from the SDK's hardware report; ``unknown`` if it fails."""
    try:
        report = detect_hardware()
    except Exception:  # a probe that fails must not lose the measurement
        return UNKNOWN, UNKNOWN
    system = _label(f"{report.os} {report.os_version}") or UNKNOWN
    name = report.cpu.name or next((gpu.name for gpu in report.gpus if gpu.name), "")
    return system, _label(name or UNKNOWN)


# --- main ----------------------------------------------------------------------------------------


#: The line above the block of a mode, which holds no date or build of its own.
PASTE_NOTE = "# Paste under `measured:` (or in the issue) with the date and llama.cpp build."


def _model_behind_fusion(args: argparse.Namespace, fusion_url: str, profile: str) -> str:
    """The model of the local inference server, which fusion does not name; else ``unknown``.

    A fusion service on another machine has an inference server of its own.
    """
    url = default_url(TOOLS_DIR, profile) if is_loopback_url(fusion_url) else None
    if url is None:
        return UNKNOWN
    try:
        return LlamaServer(url, args.timeout).props().model
    except BenchError:
        return UNKNOWN


def _run_fusion(args: argparse.Namespace) -> int:
    """--parallel or --rewrite against the fusion service."""
    base_url = check_url(args.fusion_url, args.allow_remote, "--fusion-url")
    settings = {"concurrent": args.parallel, "size": args.sizes[0], "rounds": args.repeats}
    earlier = load_run(args.compare) if args.compare else None
    if args.json or args.compare:
        profile, _source = resolve_profile_id(args.profile or "", *_profile_inputs())
        model = _model_behind_fusion(args, base_url, profile)
        if model == UNKNOWN:  # said before the measurement, not when it is compared
            raise UsageError(
                "--json and --compare need the name of the model, and the local inference server "
                "does not tell it"
            )
        settings |= {"profile": profile, "model": model}
    check_comparable(MODE_FUSION_PARALLEL, settings, earlier)
    fusion = FusionServer(base_url, args.timeout)
    fusion.health()
    where = "loopback" if is_loopback_url(base_url) else "remote"
    print(f"Fusion benchmark: {_ascii(base_url)} ({where}, no API key sent)")
    if args.label:
        print(f"  variant {args.label}")
    print("  (synthetic text; no document is read; times are measured on this side)")
    print(flush=True)

    run_id = secrets.token_hex(4)
    if args.rewrite:
        timeout_ms = args.rewrite_timeout_ms or DEFAULT_REWRITE_TIMEOUT_MS
        try:  # the discarded warm-up: the first request reads the whole system prompt
            fusion.rewrite(REWRITE_QUESTION, rewrite_turns(run_id, 0), MAX_REWRITE_TIMEOUT_MS)
        except BenchError as exc:
            if exc.status not in REWRITE_MISSES:
                raise
        result = measure_rewrite(fusion, args.repeats, timeout_ms, run_id)
        print()
        print(f"  verdict: {rewrite_verdict(result, args.max_wait_s or DEFAULT_MAX_WAIT_S)}")
        block = rewrite_block(result, args.label)
        failed = bool(result.errors) or not result.waits
    else:
        size = args.sizes[0]
        fusion.synthesize_stream(
            QUESTION_TEXT, fusion_snippets(WARMUP_PASSAGES, f"Benchmark {run_id} warm-up.")
        )
        rounds = [
            measure_fusion_parallel(fusion, size, args.parallel, f"{run_id}-{number}")
            for number in range(1, args.repeats + 1)
        ]
        answers = [answer for one in rounds for answer in one]
        for line in format_fusion_parallel(answers):
            print(line)
        block = fusion_parallel_block(answers, args.parallel, size, args.label)
        failed = any(isinstance(answer, str) for answer in answers)
        if not failed:
            pairs = [
                [(a.wall_ttft_s, a.wall_total_s) for a in one if not isinstance(a, str)]
                for one in rounds
            ]
            finish_comparison(args, MODE_FUSION_PARALLEL, settings, parallel_times(pairs), earlier)
    print()
    print(PASTE_NOTE)
    for line in block:
        print(line)
    return EXIT_FAILED if failed else 0


def _run(args: argparse.Namespace) -> int:
    args.label = args.label or ""
    check_mode(args)
    if args.fusion_url:
        return _run_fusion(args)
    from_run_file, from_env, from_state = _profile_inputs()
    profile, source = resolve_profile_id(args.profile or "", from_run_file, from_env, from_state)
    url = args.url or default_url(TOOLS_DIR, profile)
    if not url:
        raise UsageError(
            f"cannot read services.{INFERENCE_SERVICE}.port from tools/{RUN_ALL_FILE}; pass --url"
        )
    base_url = check_url(url, args.allow_remote)

    server = LlamaServer(base_url, args.timeout)
    server.health()
    info = server.props()

    where = "loopback" if is_loopback_url(base_url) else "remote"
    key = "API key sent" if server.sends_key else "no API key sent"
    print(f"Inference benchmark: {_ascii(base_url)} ({where}, {key})")
    print(
        f"  llama.cpp {info.build} | model {info.model} | "
        f"context {info.n_ctx if info.n_ctx is not None else UNKNOWN} | "
        f"profile {profile} ({source})"
    )
    if args.label:
        print(f"  variant {args.label}")
    print(
        f"  output {args.output_tokens} tokens | {args.repeats} repeats after 1 warm-up | "
        f"temperature 0 | prompt cache {'on' if args.prefix_reuse or args.alternate else 'off'}"
    )
    print("  (synthetic text; no document is read)")
    print(flush=True)

    run_id = secrets.token_hex(4)
    calibration = calibrate(server)
    warmup = parse_timings(
        server.chat(
            build_messages(WARMUP_PASSAGES, f"Benchmark {run_id} warm-up."), WARMUP_OUTPUT_TOKENS
        )
    )
    calibration = with_template_overhead(calibration, warmup.prompt_n)

    if args.parallel or args.prefix_reuse or args.alternate:
        return _run_mode(args, server, calibration, info, run_id)

    steps = plan(args.sizes, calibration, info.n_ctx, args.output_tokens)
    planned = [step for step in steps if isinstance(step, Planned)]
    skipped = [step for step in steps if isinstance(step, Skipped)]
    results = measure(server, planned, args.repeats, args.output_tokens, run_id)
    if not results:
        reasons = "; ".join(f"{s.size}: {s.reason}" for s in skipped)
        raise BenchError(f"no size fits the server's context ({reasons}); nothing measured")

    print()
    for line in format_table(results, skipped):
        print(line)
    system, hardware = machine_facts()
    report = Report(
        day=date.today().isoformat(),
        profile=profile,
        os=system,
        hardware=hardware,
        info=info,
        output_tokens=args.output_tokens,
        repeats=args.repeats,
        results=results,
        skipped=skipped,
        label=args.label,
    )
    target = f"profiles/{profile}.yaml" if profile != UNKNOWN else "profiles/<profile>.yaml"
    print()
    print(f"# Paste under `measured:` in {target} (replace `measured: {{}}` with `measured:`).")
    for line in format_measured_block(report):
        print(line)
    return 0


def _run_mode(
    args: argparse.Namespace,
    server: LlamaServer,
    calibration: Calibration,
    info: ServerInfo,
    run_id: str,
) -> int:
    """--parallel, --prefix-reuse, or --alternate, from the first --sizes value on."""
    if args.alternate:
        return _run_alternate(args, server, calibration, info, run_id)
    size = args.sizes[0]
    settings = {
        "concurrent": args.parallel,
        "size": size,
        "rounds": args.repeats,
        "output tokens": args.output_tokens,
        "model": info.model,
    }
    earlier = load_run(args.compare) if args.compare else None
    check_comparable(MODE_PARALLEL, settings, earlier)
    step = plan([size], calibration, info.n_ctx, args.output_tokens)[0]
    if isinstance(step, Skipped):
        raise BenchError(f"size {size} does not fit one slot: {step.reason}")
    if args.parallel:
        rounds = [
            measure_parallel(
                server, step.n_passages, args.parallel, args.output_tokens, f"{run_id}-{number}"
            )
            for number in range(1, args.repeats + 1)
        ]
        results = [
            dataclasses.replace(result, index=index)
            for index, result in enumerate((r for one in rounds for r in one), start=1)
        ]
        print()
        for line in format_parallel(results):
            print(line)
        if wait := slot_wait(results):
            print(wait)
        if all(r.run is not None for r in results):
            pairs = [[(r.wall_ttft_s, r.wall_total_s) for r in one] for one in rounds]
            finish_comparison(args, MODE_PARALLEL, settings, parallel_times(pairs), earlier)
        print()
        print(PASTE_NOTE)
        for line in parallel_block(results, args.parallel, size, args.label):
            print(line)
        return EXIT_FAILED if any(r.run is None for r in results) else 0
    result = measure_prefix(server, step.n_passages, args.repeats, args.output_tokens, run_id)
    print()
    print(
        f"  cold TTFT {result.cold_ttft_s:.2f} s | warm TTFT {result.warm_ttft_s:.2f} s | "
        f"{result.warm_cache_n} tokens reused | gain {result.gain * 100:.0f}%"
    )
    print()
    print(PASTE_NOTE)
    for line in prefix_block(result, args.repeats, args.label):
        print(line)
    return 0


def _run_alternate(
    args: argparse.Namespace,
    server: LlamaServer,
    calibration: Calibration,
    info: ServerInfo,
    run_id: str,
) -> int:
    """--alternate, with the --sizes values in turn as the first prompts."""
    count = args.conversations or min((info.slots or 1) + 1, MAX_CONVERSATIONS)
    sizes = (args.sizes * count)[:count]
    settings = {
        "conversations": count,
        "slots": info.slots,
        "sizes": list(sizes),
        "turns": args.repeats,
        "output tokens": args.output_tokens,
        "model": info.model,
    }
    earlier = load_run(args.compare) if args.compare else None
    check_comparable(MODE_ALTERNATE, settings, earlier)
    not_tested = cache_not_tested(count, info.slots)
    slots = UNKNOWN if info.slots is None else info.slots
    print(f"  {count} conversations take turns on a server with this many slots: {slots}")
    if not_tested:
        print(f"  no verdict on the memory for old prompts: {not_tested}")
    print(flush=True)
    growth = conversation_growth(calibration, args.repeats, args.output_tokens)
    passages: list[int] = []
    for step in plan(sizes, calibration, info.n_ctx, growth):
        if isinstance(step, Skipped):
            raise BenchError(
                f"a conversation of {args.repeats} turns that starts with {step.size} tokens does "
                f"not fit one slot: {step.reason}"
            )
        passages.append(step.n_passages)
    results = measure_alternating(server, passages, args.repeats, args.output_tokens, run_id)
    later = statistics.median(r.wall_ttft_s for r in results if r.turn > 1)
    finish_comparison(
        args, MODE_ALTERNATE, settings, {LATER_TURN: later}, earlier, no_verdict=not_tested
    )
    print()
    print(PASTE_NOTE)
    for line in alternating_block(results, args.label, info.slots):
        print(line)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return _run(args)
    except UsageError as exc:
        print(f"error: {_ascii(str(exc))}", file=sys.stderr)
        return EXIT_USAGE
    except BenchError as exc:
        print(f"error: {_ascii(str(exc))}", file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrupted.")
        sys.exit(EXIT_INTERRUPTED)
