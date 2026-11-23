"""Classifier evaluation: the same labeled files through two (or more) classifier backends.

Measures what a switch of ``classifier.backend`` would change before anyone re-classifies a
corpus with it. Every labeled file is parsed with the agent's own parsers (redaction included)
and classified per backend through ``DomainClassifier.classify_file``, the code path of the
pipeline, so the confidence gate, key repair and fallback domain all apply. The report gives,
per backend and per file, the domain and confidence, plus:

  * accuracy against ``expected`` and, more leniently, against ``expected`` + ``acceptable``;
  * the agreement rate of every pair of backends (over the files both classified);
  * a per-domain confusion table (expected domain against predicted domain);
  * latency p50 / p95 of the LLM calls that succeeded;
  * failures (connection errors, server errors, invalid JSON) and the key-repair tally.

What differs from the pipeline, on purpose:

  * No cache and no database: every file is sent to every backend.
  * The keyword pre-pass is off unless ``--keyword-pre-pass``: it decides without any LLM, so
    it would hide the backends on exactly the files it settles.
  * Suggestions for new domains are not logged and nothing is written outside ``--output``.
  * Embedded images are not harvested, so their OCR text is not part of the excerpt.

Backends come from the agent configuration (``--config``, default: the agent's usual lookup)
with per-backend overrides of any ``classifier.*`` key::

    --backend ollama
    --backend "openai,model=Qwen3.5-4B,openai_base_url=http://127.0.0.1:8005"
    --backend "ollama,label=ollama-8b,model=qwen3:8b"

The labeled set is a YAML file (``labels.example.yaml`` next to this script covers the sample
corpus); see README.md for the format. Results go to ``--output`` (JSON, default
``last-run.json`` next to this script, gitignored) and the same path with ``.md`` (Markdown),
which is also printed. Model rationales and the text of invalid answers can quote the document
and are left out unless ``--show-model-text``.

Exit codes: 0 when every backend ran (failed files included), 1 when a backend could not be
used at all, 2 for an unusable labeled set or configuration.

Usage (from the repository root)::

    uv run python agents/filesystem/eval/classifier_eval.py
    uv run python agents/filesystem/eval/classifier_eval.py --labels /path/to/private.yaml
"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import json
import logging
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import combinations
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml

from polder_agent_filesystem.classifier.domain_classifier import DomainClassifier, create_backend
from polder_agent_filesystem.config import ClassifierConfig, Settings, load_config, message_catalog
from polder_agent_filesystem.processor.parser_registry import extract_text

HERE = Path(__file__).resolve().parent
#: The checkout this script sits in (agents/filesystem/eval/ below it).
REPO_ROOT = HERE.parents[2]
DEFAULT_LABELS = HERE / "labels.example.yaml"
DEFAULT_OUTPUT = HERE / "last-run.json"
DEFAULT_BACKENDS = ("ollama", "openai")
DEFAULT_WARMUP = 1
FAILED = "(failed)"

logger = logging.getLogger("filesystem.classifier.eval")


class SetupError(Exception):
    """The labeled set, a backend spec, or the configuration is unusable."""


# --- Labeled set ------------------------------------------------------------------------


@dataclass
class LabeledFile:
    """One entry of the labeled set."""

    path: str
    abspath: Path
    expected: str
    acceptable: list[str] = field(default_factory=list)


def _keys(value: Any, where: str) -> list[str]:
    if value is None:
        return []
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list) or not all(isinstance(v, str) and v.strip() for v in items):
        raise SetupError(f"{where}: expected a domain key or a list of domain keys")
    return [v.strip().upper() for v in items]


def load_labels(path: Path, root: Path | None = None) -> list[LabeledFile]:
    """Read the labeled set. ``root`` overrides the file's ``root:`` key.

    A relative ``root:`` resolves against the directory of the labels file, so a set can sit
    next to the folder it describes and be started from anywhere.
    """
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise SetupError(f"labeled set unreadable ({path}): {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("files"), list) or not data["files"]:
        raise SetupError(f"{path}: needs a non-empty 'files:' list")

    if root is None:
        raw_root = data.get("root")
        if not isinstance(raw_root, str) or not raw_root.strip():
            raise SetupError(f"{path}: needs 'root:' (the folder the paths are relative to)")
        root = Path(raw_root)
        if not root.is_absolute():
            root = path.resolve().parent / root
    root = root.resolve()

    files: list[LabeledFile] = []
    seen: set[str] = set()
    for i, entry in enumerate(data["files"], start=1):
        if not isinstance(entry, dict):
            raise SetupError(f"{path}: entry #{i} is not a mapping")
        rel = str(entry.get("path") or "").strip()
        if not rel:
            raise SetupError(f"{path}: entry #{i} has no 'path'")
        if rel in seen:
            raise SetupError(f"{path}: '{rel}' is listed twice")
        seen.add(rel)
        expected = _keys(entry.get("expected"), f"{path}: '{rel}' expected")
        if len(expected) != 1:
            raise SetupError(f"{path}: '{rel}' needs exactly one 'expected' domain")
        abspath = root / rel
        if not abspath.is_file():
            raise SetupError(f"{path}: '{rel}' not found under {root}")
        acceptable = [
            k
            for k in _keys(entry.get("acceptable"), f"{path}: '{rel}' acceptable")
            if k != expected[0]
        ]
        files.append(LabeledFile(rel, abspath, expected[0], acceptable))
    return files


def check_labels_against_taxonomy(files: list[LabeledFile], known: list[str]) -> None:
    """Every label must be a key of the configured taxonomy, or no backend can ever match it."""
    unknown = sorted({k for f in files for k in [f.expected, *f.acceptable] if k not in known})
    if unknown:
        raise SetupError(
            f"labels outside the configured taxonomy: {', '.join(unknown)} "
            f"(taxonomy: {', '.join(known)}); pass the --config whose taxonomy the set uses"
        )


# --- Backend specs ----------------------------------------------------------------------

_CLASSIFIER_FIELDS = {f.name: f for f in dataclasses.fields(ClassifierConfig)}


@dataclass
class BackendSpec:
    """A backend type, a report label, and overrides of ``classifier.*``."""

    label: str
    backend: str
    overrides: dict[str, Any] = field(default_factory=dict)


def _coerce(name: str, raw: str) -> Any:
    default = _CLASSIFIER_FIELDS[name].default
    if isinstance(default, bool):
        if raw.lower() in {"true", "1", "yes", "on"}:
            return True
        if raw.lower() in {"false", "0", "no", "off"}:
            return False
        raise SetupError(f"{name}: expected true or false, got {raw!r}")
    try:
        if isinstance(default, int):
            return int(raw)
        if isinstance(default, float):
            return float(raw)
    except ValueError as exc:
        raise SetupError(f"{name}: expected a number, got {raw!r}") from exc
    return raw


def parse_backend_spec(text: str) -> BackendSpec:
    """Parse ``TYPE[,label=NAME][,key=value...]``; keys are ``classifier.*`` settings."""
    backend, *pairs = [part.strip() for part in text.split(",")]
    if not backend or "=" in backend:
        raise SetupError(f"--backend {text!r}: start with the backend type, e.g. 'openai'")
    label = backend
    overrides: dict[str, Any] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        key = key.strip()
        if not sep:
            raise SetupError(f"--backend {text!r}: '{pair}' is not key=value")
        if key == "label":
            label = value.strip()
        elif key == "backend":
            raise SetupError(f"--backend {text!r}: the type is the first item, not backend=")
        elif key in _CLASSIFIER_FIELDS:
            overrides[key] = _coerce(key, value.strip())
        else:
            raise SetupError(f"--backend {text!r}: unknown classifier setting '{key}'")
    return BackendSpec(label, backend, overrides)


def backend_settings(settings: Settings, spec: BackendSpec, *, keyword_pre_pass: bool) -> Settings:
    """A copy of ``settings`` for one backend; the original is left alone."""
    s = copy.deepcopy(settings)
    s.classifier = dataclasses.replace(
        s.classifier, **spec.overrides, backend=spec.backend, keyword_pre_pass=keyword_pre_pass
    )
    s.potential_domains = dataclasses.replace(s.potential_domains, enabled=False)
    return s


def endpoint(cfg: ClassifierConfig) -> str:
    """The server a backend talks to, for the report."""
    if cfg.backend == "ollama":
        return cfg.ollama_host
    if cfg.backend == "openai":
        return cfg.openai_base_url
    return ""


# --- Running ----------------------------------------------------------------------------


class _NullDb:
    """The two database calls ``DomainClassifier`` makes: no cache, nothing stored."""

    def get_classification_cache(self, file_id: int) -> tuple[None, None, None]:
        return None, None, None

    def add_potential_domain(self, *args: Any) -> None:
        return None


class _RecordingBackend:
    """Wraps a backend to time each LLM call and keep its outcome; never changes it."""

    def __init__(self, inner: Any):
        self.inner = inner
        self.latency_ms: float | None = None
        self.error: BaseException | None = None
        self.raw_domain: str | None = None

    def reset(self) -> None:
        self.latency_ms, self.error, self.raw_domain = None, None, None

    def classify(self, system_prompt: str, user_message: str) -> dict[str, Any]:
        start = time.perf_counter()
        try:
            raw: dict[str, Any] = self.inner.classify(system_prompt, user_message)
        except BaseException as exc:
            self.error = exc
            raise
        finally:
            self.latency_ms = (time.perf_counter() - start) * 1000.0
        if isinstance(raw, dict):
            self.raw_domain = str(raw.get("domain", ""))
        return raw


@dataclass
class FileResult:
    """One file through one backend."""

    path: str
    expected: str
    domain: str | None = None
    confidence: float | None = None
    method: str = ""
    raw_domain: str | None = None
    latency_ms: float | None = None
    error_type: str | None = None
    error: str | None = None
    rationale: str | None = None
    correct: bool = False
    acceptable: bool = False


#: In place of the text of an unusable answer, without ``--show-model-text``.
HIDDEN_ANSWER = "invalid answer from the model (text hidden; --show-model-text shows it)"


def _error_text(exc: BaseException, show_model_text: bool) -> str:
    # A ValueError is about the model's answer, and an answer can quote the document; transport
    # and server errors are not.
    if isinstance(exc, ValueError) and not show_model_text:
        return HIDDEN_ANSWER
    return redact_paths(str(exc))[:300]


def run_backend(
    classifier: DomainClassifier,
    recorder: _RecordingBackend,
    files: list[LabeledFile],
    texts: dict[str, str | BaseException],
    *,
    show_model_text: bool,
) -> list[FileResult]:
    """Classify every labeled file once with one backend."""
    results: list[FileResult] = []
    for i, f in enumerate(files):
        result = FileResult(path=f.path, expected=f.expected)
        text = texts[f.path]
        if isinstance(text, BaseException):
            result.method = "parse_error"
            result.error_type = type(text).__name__
            result.error = redact_paths(str(text))[:300]
            results.append(result)
            continue
        recorder.reset()
        relpath = os.path.normpath(f.path)
        cls = classifier.classify_file(i, relpath, Path(relpath).name, text)
        result.method = cls.method
        result.latency_ms = recorder.latency_ms
        result.raw_domain = recorder.raw_domain
        if recorder.error is not None:
            result.error_type = type(recorder.error).__name__
            result.error = _error_text(recorder.error, show_model_text)
        elif cls.method == "fallback":
            # The model answered, but the answer could not be used (not a JSON object, for
            # example); classify_file turned that into the fallback domain.
            result.error_type = "UnusableAnswer"
            result.error = (cls.rationale or "")[:300] if show_model_text else HIDDEN_ANSWER
        else:
            result.domain = cls.domain
            result.confidence = cls.confidence
            result.correct = cls.domain == f.expected
            result.acceptable = result.correct or cls.domain in f.acceptable
            if show_model_text:
                result.rationale = cls.rationale
        results.append(result)
    return results


def parse_files(files: list[LabeledFile], settings: Settings) -> dict[str, str | BaseException]:
    """Text per file as the pipeline stores it (redacted); an exception for a failed parse."""
    texts: dict[str, str | BaseException] = {}
    for f in files:
        try:
            texts[f.path] = extract_text(str(f.abspath), f.abspath.suffix, settings.parsers)
        except Exception as exc:
            texts[f.path] = exc
    return texts


# --- Report -----------------------------------------------------------------------------


def report_path(path: str | Path) -> str:
    """A path as the report shows it: relative to the repository root, else the file name.

    An absolute path names the user's folders, and a report gets shared.
    """
    if not str(path):
        return ""
    resolved = Path(path).resolve()
    try:
        return resolved.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return resolved.name


#: A path separator: either slash, or percent-encoded as a ``file:`` URL can write it (#104).
_SEP1 = r"(?:[\\/]|%2[fF]|%5[cC])"
#: A run of them, as ``repr`` doubles the backslashes of a Windows path.
_SEP = _SEP1 + "+"
#: A character of a file or folder name; an apostrophe only inside a word (``Jan's``).
_X = r"(?:[^\s\\/'\"<>|]|(?<=\w)'(?=\w))"
#: The same, except a percent-encoded separator.
_XS = r"(?:(?!%2[fF]|%5[cC])" + _X + ")"
#: A folder in unquoted text (single spaces inside), and the name that ends a path.
_SEGMENT = _X + r"+(?: " + _X + r"+)*"
_NAME = _X + "*"


def _quoted_char(quote_ref: str) -> str:
    """A character inside a path quoted by ``quote_ref`` (a backreference to the opening quote).

    Anything but that quote or a line break, and an apostrophe inside a word unless a drive
    letter or ``file:`` follows it, so that each opening quote ends the scan of the one before.
    """
    return rf"(?:(?!{quote_ref})[^\n]|(?<=\w)'(?![A-Za-z]:|(?i:file):)(?=\w))"


#: An absolute path in free text: a drive letter, a UNC share, a POSIX root, or a ``file:`` URL
#: without a host. A quoted one (as ``repr`` and ``OSError`` print it) runs to its closing quote,
#: spaces included; an unquoted one reads folders with single spaces inside up to its last
#: separator, then a name. Not one that follows a word character, or the ``~`` or ellipsis that
#: redaction writes, so ``and/or`` and ``~/<ellipsis>/x.pdf`` stay; after a colon only when no
#: ``//`` follows, so ``http://host/x`` stays too. Each scan ends where the next one can start,
#: so the time stays linear in the length of the text.
_ABS_PATH = re.compile(
    r"(?<=(['\"]))(?:[A-Za-z]:[\\/]|[\\/])"
    + _quoted_char(r"\1")
    + r"++(?=\1(?!\w))"
    + r"|(?:(?<![\w:/\\.~\u2026])|(?<=:)(?!//))(?:[A-Za-z]:[\\/]+|[\\/]+)(?="
    + _X
    + r")(?:"
    + _SEGMENT
    + r"[\\/]+)*"
    + _NAME
    + r"|(?<![\w+.-])(?i:file:(?://(?:localhost)?(?=/)|(?=/(?!/))))[^\s'\"<>|]+"
)

#: Where a root ends when no separator follows it (#104 item 4).
_ROOT_END = r"(?=$|[\s'\"`)\]},;:]|[.!?](?:\s|$))"
#: A root starts only at the start of a run of separators, which keeps a long run linear.
_ROOT_START = r"(?<![\\/])(?<!%2[fF])(?<!%5[cC])"
#: An optional ``file:`` URL prefix in front of a root, dropped from the output (#104 item 6).
#: The passes match it, like the roots, in any letter case.
_FILE_URL = r"(?:file:(?://(?:localhost)?)?/?)?"


def _char(c: str) -> str:
    """A pattern for one character of a root: as is, percent-encoded, or percent-encoded NFD."""
    forms = dict.fromkeys([c, quote(c, safe=""), quote(unicodedata.normalize("NFD", c), safe="")])
    if len(forms) == 1:
        return re.escape(c)
    return "(?:" + "|".join(map(re.escape, forms)) + ")"


def _root_form(root: str) -> str:
    """A pattern for ``root`` with any run of separators between its parts."""
    parts = [p for p in re.split(r"[\\/]+", root) if p]
    form = _SEP.join("".join(_char(c) for c in p) for p in parts)
    return _SEP + form if root.startswith(("\\", "/")) else form


def _real_home(home: str) -> str:
    """The home with its symlinks resolved (and, on Windows, its short names expanded)."""
    return os.path.realpath(home) if os.path.isabs(home) else home


def _roots() -> list[tuple[str, bool]]:
    """The repository root and the home (as written and as its real path), longest first.

    Each is NFC-normalized without trailing separators, and ``True`` marks a home. Longest first,
    so a repository inside the home, or inside its real path, wins. A repository root that is the
    home itself is redacted as the home.
    """
    home = str(Path.home())
    roots: dict[str, bool] = {}
    for root, is_home in ((str(REPO_ROOT), False), (home, True), (_real_home(home), True)):
        plain = unicodedata.normalize("NFC", root).rstrip("\\/")
        if len(plain) >= 2:  # a home of "/" would match everything
            roots[plain] = roots.get(plain, False) or is_home
    return sorted(roots.items(), key=lambda item: len(item[0]), reverse=True)


def _last(path: str) -> str:
    """The last segment of ``path``; empty without one."""
    parts = [p for p in re.split(_SEP, path) if p]
    return parts[-1] if parts else ""


def _below_home(rest: str | None) -> str:
    """``~`` for the home itself, ``~/<name>`` right below it, and ``~/\u2026/<name>`` deeper.

    A path that ends in a separator names a folder, which can be an account folder (such as
    ``GoogleDrive-<email>``), so it becomes ``~/\u2026``.
    """
    parts = [p for p in re.split(_SEP, rest or "") if p]
    if not parts:
        return "~"
    if re.search(_SEP + r"\Z", rest or ""):
        return "~/\u2026"
    return "~/" + parts[0] if len(parts) == 1 else "~/\u2026/" + parts[-1]


def _home_sub(m: re.Match[str]) -> str:
    """A home match as ``~``, or a path in a folder that starts with the home's name as its last
    segment (``/home/jan smith/x.pdf`` becomes ``x.pdf``); inside its quotes when quoted.

    As below the home, such a path that ends in a separator names a folder, maybe an account's,
    so it becomes ``…``.
    """
    q = m.groupdict().get("q") or ""
    if not m["sib"]:
        return q + _below_home(m["rest"]) + q
    if re.search(_SEP + r"\Z", m["rest"]):
        return q + "…" + q
    return q + _last(m["rest"]) + q


def redact_paths(text: str) -> str:
    """``text`` with its absolute paths as the report shows them (#67, #104).

    Error texts can name a file by its absolute path (an ``OSError`` does), which names the
    user's folders, and a report gets shared. A path under the repository becomes relative to it
    (``conf/x.yaml``; the root itself is ``.``). The home folder becomes ``~``, a file right
    below it ``~/x.pdf``, a deeper one ``~/\u2026/x.pdf``, and a folder path that ends in a
    separator ``~/\u2026``: a folder below the home can name an account, as
    ``GoogleDrive-<email>`` does. A path in a folder whose name starts with the home's
    (``/home/jan smith/x.pdf``) keeps its last segment only, or becomes ``…`` when it ends
    in a separator. Any other path keeps its last segment only.

    The home is also recognized by its real path (a symlinked home, a Windows short name), and
    both roots in another letter case, with forward slashes or (doubled) backslashes, in either
    Unicode normalization, percent-encoded (separators included), and after a ``file:`` prefix,
    which is dropped. Case folding is simple: ``\u00df`` does not match ``SS``. The result is
    NFC-normalized. The time is linear in the length of ``text``, so callers redact a long
    error text whole before they cut it.

    Accepted limits:

    - These keep more than a file name. A path right after a word character
      (``-m/srv/x.gguf``, ``host:8005/v1``) and a ``file:`` URL with a host
      (``file://nas/share/x.pdf``) stay as they are. A folder path below the home without a
      trailing separator shows its last folder (``~/\u2026/GoogleDrive-<email>``). A folder
      whose name starts with the home's, with nothing below it, keeps the rest of its name
      (home ``/home/jan`` turns ``/home/jan smith`` into ``~ smith``). In unquoted text, a
      folder name with an apostrophe at the edge of a word, two spaces, a tab, or one of
      ``"<>|`` (or a ``"`` inside a double-quoted path) ends the path there, so the folders
      after it stay (``/srv/Jans' Docs/Clients/x.pdf``). An ``OSError`` quotes such a path in
      double quotes, which is covered.
    - A root written with a percent-encoded letter (``Jos%65``) is not recognized, so its path
      keeps its last segment, not ``~``. A file name below the home keeps its percent-encoding.
    - These redact too much. An unquoted folder name can hold single spaces, so the words
      between a path and a later separator are dropped (``/srv/x.pdf and/or y`` becomes
      ``or y``), and redaction can run text together: a repository root ``/app`` turns
      ``http://127.0.0.1:8005/app/v1`` into ``http://127.0.0.1:8005v1``, and a path after
      ``]`` or ``::`` loses its separator (``http://[::1]/v1`` becomes ``http://[::1]v1``).
    """
    text = unicodedata.normalize("NFC", text)
    for root, is_home in _roots():
        form = _ROOT_START + _FILE_URL + _root_form(root)
        if not is_home:
            text = re.sub(form + _SEP, "", text, flags=re.IGNORECASE)
            text = re.sub(form + _ROOT_END, ".", text, flags=re.IGNORECASE)
            continue
        # A quoted path runs to its closing quote, spaces included. The possessive quantifiers
        # are safe (the closing quote can only follow the last character they take) and keep a
        # quote without a closing one linear.
        qc = _quoted_char("(?P=q)")
        quoted = (
            r"(?P<q>['\"])"
            + form
            + rf"(?:(?P<sib>(?:(?!{_SEP1}){qc})++)?(?P<rest>{_SEP1}{qc}*+))?(?P=q)(?!\w)"
        )
        text = re.sub(quoted, _home_sub, text, flags=re.IGNORECASE)
        unquoted = form + (
            rf"(?:(?P<sib>{_XS}*(?: {_XS}+)*)(?P<rest>{_SEP}(?:{_SEGMENT}{_SEP})*{_NAME})"
            rf"|{_ROOT_END})"
        )
        text = re.sub(unquoted, _home_sub, text, flags=re.IGNORECASE)
    return _ABS_PATH.sub(lambda m: _last(m.group(0)), text)


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile (0..100); None without values."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, round(pct / 100.0 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def backend_summary(results: list[FileResult]) -> dict[str, Any]:
    """Accuracy, failures, latency and confusion of one backend's results."""
    n = len(results)
    failures = [r for r in results if r.error_type]
    latencies = [r.latency_ms for r in results if r.latency_ms is not None and not r.error_type]
    confusion: dict[str, dict[str, int]] = {}
    for r in results:
        predicted = r.domain if r.domain is not None else FAILED
        row = confusion.setdefault(r.expected, {})
        row[predicted] = row.get(predicted, 0) + 1
    return {
        "files": n,
        "classified": n - len(failures),
        "failures": len(failures),
        "correct": sum(r.correct for r in results),
        "accuracy": (sum(r.correct for r in results) / n) if n else None,
        "accuracy_acceptable": (sum(r.acceptable for r in results) / n) if n else None,
        # The final domain is not what the model said: the confidence gate sent the file to
        # the fallback domain, a mangled key was repaired, or an unknown key fell back.
        "changed_after_model": sum(
            1
            for r in results
            if r.domain is not None and r.raw_domain is not None and r.raw_domain != r.domain
        ),
        "latency_ms_p50": percentile(latencies, 50),
        "latency_ms_p95": percentile(latencies, 95),
        "confusion": confusion,
    }


def agreement(results: dict[str, list[FileResult]]) -> list[dict[str, Any]]:
    """Pairwise agreement over the files both backends classified."""
    pairs = []
    for a, b in combinations(results, 2):
        both = [
            (x, y)
            for x, y in zip(results[a], results[b], strict=True)
            if x.domain is not None and y.domain is not None
        ]
        agree = sum(1 for x, y in both if x.domain == y.domain)
        pairs.append(
            {
                "a": a,
                "b": b,
                "compared": len(both),
                "agree": agree,
                "rate": (agree / len(both)) if both else None,
            }
        )
    return pairs


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{100 * value:.1f}%"


def _ms(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0f}"


def _cell(r: FileResult, acceptable: list[str]) -> str:
    if r.error_type:
        return f"FAILED ({r.error_type})"
    conf = "" if r.confidence is None else f" {r.confidence:.2f}"
    verdict = "ok" if r.correct else ("acceptable" if r.domain in acceptable else "miss")
    return f"{r.domain}{conf} {verdict}"


def render_markdown(report: dict[str, Any], files: list[LabeledFile]) -> str:
    """The report as Markdown tables."""
    backends: list[dict[str, Any]] = report["backends"]
    ran = [b for b in backends if b["status"] == "ok"]
    lines = [
        "# Classifier eval",
        "",
        f"- Run: {report['started_at']}",
        f"- Labeled set: `{report['labels']}` ({len(files)} files)",
        f"- Configuration: `{report['config']}`",
        f"- Keyword pre-pass: {'on' if report['keyword_pre_pass'] else 'off'}",
        "",
        "## Backends",
        "",
        "| Backend | Type | Model | Endpoint | Status | Failures | Accuracy | "
        "Accuracy (acceptable) | p50 ms | p95 ms |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for b in backends:
        s = b.get("summary") or {}
        lines.append(
            f"| {b['label']} | {b['backend']} | {b['model']} | {b['endpoint']} | {b['status']} "
            f"| {s.get('failures', 'n/a')} | {_pct(s.get('accuracy'))} "
            f"| {_pct(s.get('accuracy_acceptable'))} | {_ms(s.get('latency_ms_p50'))} "
            f"| {_ms(s.get('latency_ms_p95'))} |"
        )

    if report["agreement"]:
        lines += [
            "",
            "## Agreement",
            "",
            "| Pair | Files compared | Agree | Rate |",
            "|---|---|---|---|",
        ]
        for p in report["agreement"]:
            lines.append(
                f"| {p['a']} / {p['b']} | {p['compared']} | {p['agree']} | {_pct(p['rate'])} |"
            )

    if ran:
        acceptable = {f.path: f.acceptable for f in files}
        header = "| File | Expected | " + " | ".join(b["label"] for b in ran) + " |"
        lines += ["", "## Per file", "", header, "|---|---|" + "---|" * len(ran)]
        for i, f in enumerate(files):
            cells = " | ".join(_cell(b["results"][i], acceptable[f.path]) for b in ran)
            lines.append(f"| `{f.path}` | {f.expected} | {cells} |")
        lines += [
            "",
            "A cell is the final domain, its confidence, and `ok` (the expected domain), "
            "`acceptable` (listed under `acceptable`), or `miss`.",
        ]

        for b in ran:
            confusion: dict[str, dict[str, int]] = b["summary"]["confusion"]
            predicted = sorted({p for row in confusion.values() for p in row})
            lines += [
                "",
                f"## Confusion: {b['label']}",
                "",
                "| Expected \\ predicted | " + " | ".join(predicted) + " |",
                "|---|" + "---|" * len(predicted),
            ]
            for expected in sorted(confusion):
                row = confusion[expected]
                lines.append(
                    f"| {expected} | " + " | ".join(str(row.get(p, "")) for p in predicted) + " |"
                )

    failures = [f"- {b['label']}: not used ({b['status']})" for b in backends if b not in ran]
    failures += [
        f"- {b['label']}: `{r.path}`: {r.error_type}: {r.error}"
        for b in ran
        for r in b["results"]
        if r.error_type is not None
    ]
    if failures:
        lines += ["", "## Failures", "", *failures]
    return "\n".join(lines) + "\n"


def write_report(report: dict[str, Any], files: list[LabeledFile], output: Path) -> str:
    """Write JSON to ``output`` and Markdown next to it; return the Markdown."""
    serializable = copy.copy(report)
    serializable["backends"] = [
        {**b, "results": [dataclasses.asdict(r) for r in b["results"]]} for b in report["backends"]
    ]
    markdown = render_markdown(report, files)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(serializable, indent=2, ensure_ascii=False), encoding="utf-8")
    output.with_suffix(".md").write_text(markdown, encoding="utf-8")
    return markdown


# --- Main -------------------------------------------------------------------------------


def evaluate(
    settings: Settings,
    files: list[LabeledFile],
    specs: list[BackendSpec],
    *,
    labels: str = "",
    keyword_pre_pass: bool = False,
    warmup: int = DEFAULT_WARMUP,
    show_model_text: bool = False,
    backend_factory: Any = None,
) -> dict[str, Any]:
    """Run every backend over the labeled set; return the report (results not yet serialized).

    ``backend_factory(settings, catalog)`` builds a backend; default: the agent's own
    ``create_backend``.
    """
    factory = backend_factory if backend_factory is not None else create_backend
    catalog = message_catalog(settings.language)
    texts = parse_files(files, settings)
    parsed = [f for f in files if not isinstance(texts[f.path], BaseException)]
    backends: list[dict[str, Any]] = []
    results_by_label: dict[str, list[FileResult]] = {}
    for spec in specs:
        s = backend_settings(settings, spec, keyword_pre_pass=keyword_pre_pass)
        entry: dict[str, Any] = {
            "label": spec.label,
            "backend": spec.backend,
            "model": s.classifier.model,
            "endpoint": endpoint(s.classifier),
            "structured_output": s.classifier.structured_output,
            "status": "ok",
            "results": [],
        }
        backends.append(entry)
        try:
            inner = factory(s, catalog)
        except Exception as exc:  # a missing optional client, a refused URL, a bad type
            entry["status"] = f"could not start: {type(exc).__name__}: {redact_paths(str(exc))}"
            continue
        # The model the server says it serves (llama-server ignores classifier.model), a path
        # reduced to its file name.
        entry["model"] = getattr(inner, "model_name", None) or entry["model"]
        probe = getattr(inner, "is_available", None)
        if callable(probe) and not probe():
            entry["status"] = f"not reachable at {entry['endpoint']} (or the model is missing)"
            continue

        recorder = _RecordingBackend(inner)
        if parsed and warmup > 0:
            # Loads the model, so the first measured file does not pay for it.
            first = parsed[0]
            warm = DomainClassifier(s, _NullDb(), backend=recorder, catalog=catalog)
            for _ in range(warmup):
                warm.classify_file(-1, first.path, Path(first.path).name, str(texts[first.path]))

        classifier = DomainClassifier(s, _NullDb(), backend=recorder, catalog=catalog)
        results = run_backend(classifier, recorder, files, texts, show_model_text=show_model_text)
        entry["results"] = results
        entry["summary"] = backend_summary(results)
        entry["key_resolution"] = classifier.log_resolve_stats()
        results_by_label[spec.label] = results
        close = getattr(inner, "close", None)
        if callable(close):
            close()

    return {
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "config": report_path(settings.source_path),
        "labels": report_path(labels),
        "keyword_pre_pass": keyword_pre_pass,
        "backends": backends,
        "agreement": agreement(results_by_label),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare classifier backends on a labeled set of files.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="filesystem agent configuration (default: the agent's usual lookup: "
        "POLDER_FILESYSTEM_CONFIG, then config.yaml, then config.example.yaml)",
    )
    parser.add_argument(
        "--labels",
        type=Path,
        default=DEFAULT_LABELS,
        help=f"labeled set (YAML; default: {DEFAULT_LABELS.name}, the sample corpus)",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="folder the labeled paths are relative to (overrides the set's 'root:')",
    )
    parser.add_argument(
        "--backend",
        action="append",
        default=None,
        metavar="TYPE[,label=NAME][,key=value...]",
        help="a backend to evaluate, with classifier.* overrides; repeat it "
        f"(default: {' and '.join(DEFAULT_BACKENDS)})",
    )
    parser.add_argument(
        "--keyword-pre-pass",
        action="store_true",
        help="let the keyword pre-pass decide first, as the pipeline does (default: off)",
    )
    parser.add_argument(
        "--warmup",
        type=int,
        default=DEFAULT_WARMUP,
        help=f"unmeasured calls per backend before the run, to load the model "
        f"(default {DEFAULT_WARMUP})",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help="JSON report; the Markdown goes next to it with .md (default: last-run.json here)",
    )
    parser.add_argument(
        "--show-model-text",
        action="store_true",
        help="include model rationales and invalid answers (they can quote documents)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    try:
        specs = [parse_backend_spec(t) for t in (args.backend or DEFAULT_BACKENDS)]
        labels = [s.label for s in specs]
        if len(set(labels)) != len(labels):
            raise SetupError("two backends share a label; add label=NAME to one of them")
        try:
            settings = load_config(args.config)
        except (OSError, ValueError) as exc:
            raise SetupError(f"configuration: {exc}") from exc
        files = load_labels(args.labels, args.root)
        check_labels_against_taxonomy(files, settings.domains.keys())
    except SetupError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    report = evaluate(
        settings,
        files,
        specs,
        labels=str(args.labels),
        keyword_pre_pass=args.keyword_pre_pass,
        warmup=args.warmup,
        show_model_text=args.show_model_text,
    )
    markdown = write_report(report, files, args.output)
    print(markdown)
    print(f"Report: {args.output} and {args.output.with_suffix('.md')}")
    return 0 if all(b["status"] == "ok" for b in report["backends"]) else 1


if __name__ == "__main__":
    sys.exit(main())
