#!/usr/bin/env python3
"""Update test: a data folder written by the previous release must work with this build (#471).

An update replaces the install folder and keeps the data folder (ADR 0007). This script proves
that for the parts an update must keep: ``state.json``, the filesystem agent's configuration,
database and index shards, and the gateway's ``threads.db``. It never starts a model: a stand-in
classifier and a stand-in embedder replace the language model and the embedding server, the same
way the offline tests of the agent do. Every document it indexes is synthetic and written by the
script itself.

Three subcommands::

    # Everything, as CI runs it: the previous release's code from its git tag writes the data
    # folder, then this checkout's code opens it.
    python3 tools/update_check.py run [--previous v0.1.0-rc.1] [--work DIR] [--no-gateway]

    # One side each; run them with the Python environment of the code under test.
    python tools/update_check.py seed  --data-dir DIR --corpus DIR [--threads-db FILE]
    python tools/update_check.py check --data-dir DIR --corpus DIR [--threads-db FILE]

``run`` checks out the previous release with ``git worktree add`` into ``--work`` (a temporary
folder by default), installs its Python packages with ``uv sync`` and its gateway with ``pnpm
install``, creates ``threads.db`` with that release's migrations, and runs ``seed`` with that
release's Python. It then applies this checkout's migrations (``pnpm --filter @polder-ai/api
migration:run``, which needs ``pnpm install`` in this checkout) and runs ``check`` with this
checkout's Python. Without ``--previous`` it takes the newest ``v*`` tag before ``HEAD``
(``git describe``), so the clone needs its tags.

``check`` passes when:

- ``state.json`` still names the recorded profile and this build still has that profile;
- the agent configuration of the previous release still loads;
- the old index shards load and answer a search before anything is rebuilt, and the keyword
  index of hybrid search (#296) is built in memory for them;
- the next pipeline run finds every document again (none counts as new or missing), reads again
  exactly the documents whose parser version moved on (Word files after #354/#463), and the next
  index rebuild writes the keyword index of every shard and makes the text that only the new
  parser reads searchable;
- the thread, its messages and the saved setting in ``threads.db`` are still there.

The ``seed`` side must stay runnable with the previous release's code, so it uses only the agent
and SDK interfaces that release already had. Imports of Polder packages happen inside the
functions: the module itself needs the standard library only.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

#: The profile ``seed`` records in ``state.json``; ``check`` loads it from this build.
PROFILE_ID = "cpu-16gb"

#: The words each synthetic document holds. ``HEADER_TEXT`` sits in the page header of the Word
#: file: a parser before docx version 8 does not read headers, the current one does (#354).
TXT_NAME = "meeting-notes.txt"
TXT_TEXT = (
    "Meeting notes for the example.com intranet migration, agreed on the quarterly review. "
    "The team moves the wiki first, then the file shares, and checks every link afterwards."
)
DOCX_NAME = "invoice.docx"
DOCX_BODY = "Invoice INV-2026-0042 for the example.com hosting contract, amount due 1250 euro."
HEADER_TEXT = "Kwartaalrapport Zuiderhaven"

#: What ``seed`` stores in ``threads.db``. The ids are fixed, so ``check`` can look them up.
THREAD_ID = "00000000-0000-4000-8000-000000000471"
USER_ID = "anonymous"
THREAD_TITLE = "Update test thread"
MESSAGES = (
    ("00000000-0000-4000-8000-000000000472", "user", "Which invoice is due?"),
    ("00000000-0000-4000-8000-000000000473", "assistant", "Invoice INV-2026-0042 is due."),
)
SETTING_KEY = "branding.productName"
SETTING_VALUE = json.dumps("Polder update test")

DIMENSION = 64

logger = logging.getLogger("update_check")


class UpdateCheckError(AssertionError):
    """The data folder of the previous release does not work with this build."""


# --- stand-ins for the models -------------------------------------------------------------------


class HashingEmbedder:
    """A deterministic bag-of-words embedder: each word lands on a dimension by its hash.

    The same text gets the same vector in every process and Python version, so a shard written
    by the previous release answers a query embedded by this build.
    """

    dimension = DIMENSION

    def embed(self, texts: list[str], show_progress_bar: bool | None = None) -> Any:
        """Embed ``texts`` into unit vectors (numpy, float32)."""
        import numpy as np

        out = np.zeros((len(texts), self.dimension), dtype="float32")
        for row, text in enumerate(texts):
            out[row, -1] = 0.1  # never a zero vector
            for word in re.findall(r"\w+", text.lower()):
                digest = hashlib.sha256(word.encode("utf-8")).digest()
                out[row, digest[0] % (self.dimension - 1)] += 1.0
            out[row] /= float(np.linalg.norm(out[row]))
        return out


class StubClassifier:
    """Puts Word files in one domain and everything else in the fallback domain.

    Two shards, so the rebuild after the update both re-embeds one (the Word file is read
    again) and leaves the other alone (its keyword index is only backfilled).
    """

    def __init__(self, word_domain: str, other_domain: str) -> None:
        self.word_domain = word_domain
        self.other_domain = other_domain

    def classify_file(self, file_id: int, relpath: str, filename: str, full_text: str) -> Any:
        """Return a fixed classification for the file."""
        from polder_agent_filesystem.storage.models import ClassificationResult

        domain = self.word_domain if filename.lower().endswith(".docx") else self.other_domain
        return ClassificationResult(
            domain=domain, confidence=0.9, method="keyword", input_hash="update-check"
        )

    def log_resolve_stats(self) -> dict[str, Any]:
        """Part of the classifier interface the orchestrator calls."""
        return {}


@contextlib.contextmanager
def _fake_embedder() -> Iterator[HashingEmbedder]:
    """Make every IndexManager of the agent use :class:`HashingEmbedder`."""
    from polder_agent_filesystem.rag import index_manager

    # Typed loosely: the stand-in is not one of the agent's embedder classes.
    module: Any = index_manager
    fake = HashingEmbedder()
    original = module.get_corpus_embedder
    module.get_corpus_embedder = lambda config: fake
    try:
        yield fake
    finally:
        module.get_corpus_embedder = original


@contextlib.contextmanager
def _captured_log() -> Iterator[io.StringIO]:
    """Capture the agent's INFO log lines; the handlers already in place still print them."""
    buffer = io.StringIO()
    handler = logging.StreamHandler(buffer)
    handler.setLevel(logging.INFO)
    root = logging.getLogger()
    previous = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    try:
        yield buffer
    finally:
        root.removeHandler(handler)
        root.setLevel(previous)


def _has_backfill_line(log_text: str) -> bool:
    """Whether the log has a backfill line: ``keyword index written`` without ``Saved shard``.

    ``IndexManager.save()`` logs the same phrase (#471) when it writes the keyword index with a
    rebuilt shard; only the backfill of an unchanged shard logs it on its own.
    """
    return any(
        "keyword index written" in line and "Saved shard" not in line
        for line in log_text.splitlines()
    )


# --- the data folder ----------------------------------------------------------------------------


def write_corpus(corpus: Path) -> None:
    """Write the synthetic documents: a text file and a Word file with a page header."""
    import docx

    corpus.mkdir(parents=True, exist_ok=True)
    (corpus / TXT_NAME).write_text(TXT_TEXT + "\n", encoding="utf-8")
    document = docx.Document()
    document.sections[0].header.paragraphs[0].text = HEADER_TEXT
    document.add_paragraph(DOCX_BODY)
    document.save(str(corpus / DOCX_NAME))


def _agent_config_file(data_dir: Path) -> Path:
    return data_dir / "config" / "agents" / "filesystem" / "config.yaml"


def _install_agent_config(data_dir: Path) -> Path:
    """Copy the agent's example configuration into the data folder, as setup does."""
    from polder_agent_filesystem.config import agent_dir

    target = _agent_config_file(data_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(agent_dir() / "config.example.yaml", target)
    return target


def _domains(settings: Any) -> tuple[str, str]:
    fallback = settings.domains.fallback_domain
    known = [d.key for d in settings.domains.known if d.key != fallback]
    if not known:
        raise UpdateCheckError("the agent configuration has no domain besides the fallback")
    return known[0], fallback


def _open_database(settings: Any) -> Any:
    from polder_agent_filesystem.storage.database import Database

    db = Database(settings.storage.database_path)
    db.initialize()
    return db


def _run_pipeline(settings: Any, db: Any) -> Any:
    from polder_agent_filesystem.pipeline.orchestrator import PipelineOrchestrator

    word_domain, other_domain = _domains(settings)
    classifier = StubClassifier(word_domain, other_domain)
    return PipelineOrchestrator(settings, db, classifier=classifier).run()


def _rebuild_index(settings: Any, db: Any) -> list[str]:
    """Run the index rebuild for every domain, as ``polder-filesystem-rebuild-index`` does."""
    from polder_agent_filesystem.cli import rebuild_index

    domains = sorted({*_domains(settings)})
    with _fake_embedder():
        for domain in domains:
            rebuild_index._process_domain(db, domain, settings, False)
    return domains


def _hardware_report() -> Any:
    from polder_sdk.hardware import HardwareReport

    return HardwareReport(os="linux", platform="Linux", arch="x86_64")


def seed(data_dir: Path, corpus: Path, threads_db: Path | None = None) -> None:
    """Write a data folder the way a release writes it: profile, configuration, index, thread.

    Runs with the code of the release under test (in CI the previous release). Needs
    ``POLDER_DATA_DIR`` set to ``data_dir`` and ``POLDER_FILESYSTEM_ROOT`` to ``corpus``.
    """
    from polder_agent_filesystem.config import load_config
    from polder_sdk.profile import record_profile_state

    _require_environment(data_dir, corpus)
    write_corpus(corpus)
    record_profile_state(PROFILE_ID, _hardware_report())
    _install_agent_config(data_dir)
    settings = load_config()
    db = _open_database(settings)
    try:
        result = _run_pipeline(settings, db)
        if result.status != "done" or result.files_new != 2:
            raise UpdateCheckError(f"seed: pipeline run ended {result.status}: {result!r}")
        _rebuild_index(settings, db)
    finally:
        db.close()
    if threads_db is not None:
        seed_threads(threads_db)
    logger.info("seed: data folder written to %s", data_dir)


def seed_threads(threads_db: Path) -> None:
    """Store a thread with two messages and a saved setting in a migrated ``threads.db``."""
    if not threads_db.is_file():
        raise UpdateCheckError(f"seed: {threads_db} does not exist; run the migrations first")
    now = 1_766_300_000_000
    with contextlib.closing(sqlite3.connect(threads_db)) as conn, conn:
        conn.execute(
            "INSERT INTO users (id, created_at, last_seen_at) VALUES (?, ?, ?)",
            (USER_ID, now, now),
        )
        conn.execute(
            "INSERT INTO threads (id, user_id, title, created_at, updated_at, message_count) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (THREAD_ID, USER_ID, THREAD_TITLE, now, now, len(MESSAGES)),
        )
        for offset, (message_id, role, content) in enumerate(MESSAGES):
            conn.execute(
                "INSERT INTO messages (id, thread_id, role, content, mode, created_at) "
                "VALUES (?, ?, ?, ?, 'local', ?)",
                (message_id, THREAD_ID, role, content, now + offset),
            )
        conn.execute(
            "INSERT INTO app_settings (key, value, updated_at, updated_by) VALUES (?, ?, ?, ?)",
            (SETTING_KEY, SETTING_VALUE, now, USER_ID),
        )


def _require_environment(data_dir: Path, corpus: Path) -> None:
    expected = {"POLDER_DATA_DIR": data_dir, "POLDER_FILESYSTEM_ROOT": corpus}
    for name, path in expected.items():
        value = os.environ.get(name, "")
        if not value or Path(value).resolve() != path.resolve():
            raise UpdateCheckError(f"set {name} to {path}")


# --- the check ----------------------------------------------------------------------------------


@dataclass
class CheckReport:
    """What ``check`` found; ``problems`` empty means the update works."""

    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def expect(self, ok: bool, problem: str) -> bool:
        """Record ``problem`` unless ``ok``; return ``ok``."""
        if not ok:
            self.problems.append(problem)
        return ok


def check(data_dir: Path, corpus: Path, threads_db: Path | None = None) -> CheckReport:
    """Open the data folder of the previous release with this build; see the module docstring.

    Runs with this checkout's code. Raises :class:`UpdateCheckError` listing every problem.
    """
    _require_environment(data_dir, corpus)
    report = CheckReport()
    _check_state(report)
    settings = _check_config(report, data_dir)
    if settings is not None:
        _check_index(report, settings)
    if threads_db is not None:
        check_threads(report, threads_db)
    for note in report.notes:
        logger.info("check: %s", note)
    if report.problems:
        raise UpdateCheckError(
            "the previous release's data folder does not work with this build:\n- "
            + "\n- ".join(report.problems)
        )
    logger.info("check: the previous release's data folder works with this build")
    return report


def _check_state(report: CheckReport) -> None:
    from polder_sdk.profile import load_profile, read_profile_state

    try:
        state = read_profile_state()
    except Exception as exc:  # any failure to read the old state.json is the finding
        report.expect(False, f"state.json cannot be read: {exc}")
        return
    if not report.expect(
        state is not None and state.profile_id == PROFILE_ID,
        f"state.json lost the recorded profile {PROFILE_ID!r}: {state!r}",
    ):
        return
    try:
        load_profile(PROFILE_ID)
    except Exception as exc:
        report.expect(False, f"the recorded profile {PROFILE_ID!r} no longer loads: {exc}")
        return
    report.notes.append(f"state.json keeps profile {PROFILE_ID}")


def _check_config(report: CheckReport, data_dir: Path) -> Any:
    from polder_agent_filesystem.config import load_config

    config_file = _agent_config_file(data_dir)
    if not report.expect(config_file.is_file(), f"{config_file} is missing"):
        return None
    try:
        settings = load_config()
    except Exception as exc:
        report.expect(False, f"the previous release's agent configuration does not load: {exc}")
        return None
    report.notes.append("the agent configuration of the previous release loads")
    return settings


def _files(db: Any) -> dict[str, dict[str, Any]]:
    """The agent's file rows by file name."""
    return {Path(abspath).name: row for abspath, row in db.get_files_index().items()}


def _keyword_hits(settings: Any, domain: str, query: str) -> list[dict[str, Any]]:
    from polder_agent_filesystem.rag.index_manager import IndexManager

    mgr = IndexManager(settings.embeddings, domain=domain)
    rows = mgr.keyword_rows(query, 5)
    if not rows:
        # The search never waits for a keyword index it has to build (#296); this check does.
        mgr.wait_for_keyword_index(timeout=60)
        rows = mgr.keyword_rows(query, 5)
    return [mgr.record(row) for row, _score in rows]


def _dense_hits(settings: Any, domain: str, query: str) -> list[dict[str, Any]]:
    from polder_agent_filesystem.rag.index_manager import IndexManager

    mgr = IndexManager(settings.embeddings, domain=domain)
    query_vector = HashingEmbedder().embed([query])
    return list(mgr.search_with_embedded_query(query_vector, k=5))


def _check_index(report: CheckReport, settings: Any) -> None:
    from polder_agent_filesystem.pipeline.versioning import parser_version_for

    word_domain, other_domain = _domains(settings)
    try:
        db = _open_database(settings)
    except Exception as exc:
        report.expect(False, f"the agent database does not open: {exc}")
        return
    try:
        before = _files(db)
        if not report.expect(
            set(before) == {TXT_NAME, DOCX_NAME},
            f"the agent database lost documents: it lists {sorted(before)}",
        ):
            return
        reread = sorted(
            name
            for name, row in before.items()
            if (row["parser_version"] or 0) < parser_version_for(row["extension"])
        )

        # 1. Before any rebuild: the old shards answer, the keyword index comes from memory.
        with _captured_log() as log:
            try:
                dense = _dense_hits(settings, word_domain, DOCX_BODY)
                keyword = _keyword_hits(settings, word_domain, "INV-2026-0042")
            except Exception as exc:
                report.expect(False, f"the previous release's index does not load: {exc}")
                return
        report.expect(
            any(Path(str(h.get("abspath", ""))).name == DOCX_NAME for h in dense),
            "a search in the previous release's index does not find the Word file",
        )
        report.expect(
            any(Path(str(h.get("abspath", ""))).name == DOCX_NAME for h in keyword),
            "a keyword search in the previous release's index does not find the invoice number",
        )
        if "building the keyword index in memory" in log.getvalue():
            report.notes.append("the old shards have no keyword index yet: built in memory")

        # 2. The next pipeline run: nothing new or lost, exactly the bumped files read again.
        with _captured_log() as log:
            result = _run_pipeline(settings, db)
        report.expect(result.status == "done", f"the pipeline run ended {result.status}")
        report.expect(
            result.files_new == 0 and result.files_missing == 0,
            f"the pipeline run lost track of documents: {result.partition_line()}",
        )
        report.expect(
            result.files_resumed == len(reread),
            f"expected {len(reread)} document(s) read again ({', '.join(reread) or 'none'}): "
            f"{result.partition_line()}",
        )
        if reread:
            report.notes.append(
                f"{len(reread)} document(s) read again by a newer parser: {', '.join(reread)} "
                f"({result.partition_line()})"
            )

        # 3. The next index rebuild: keyword indexes on disk, new parser output searchable.
        with _captured_log() as log:
            _rebuild_index(settings, db)
        for domain in (word_domain, other_domain):
            path = Path(settings.embeddings.index_dir) / (
                f"{settings.embeddings.index_prefix}_kw_{domain}.sqlite"
            )
            report.expect(path.is_file(), f"the rebuild wrote no keyword index for {domain}")
        if _has_backfill_line(log.getvalue()):
            report.notes.append("the rebuild backfilled the keyword index of an unchanged shard")
        after = _files(db)
        if DOCX_NAME in reread:
            report.expect(
                after[DOCX_NAME]["parser_version"] == parser_version_for("docx"),
                "the Word file kept its old parser version after the pipeline run",
            )
            report.expect(
                any(
                    Path(str(h.get("abspath", ""))).name == DOCX_NAME
                    for h in _keyword_hits(settings, word_domain, HEADER_TEXT)
                ),
                "the text the newer Word parser reads is not searchable after the rebuild",
            )
        report.expect(
            any(
                Path(str(h.get("abspath", ""))).name == TXT_NAME
                for h in _keyword_hits(settings, other_domain, "intranet migration")
            ),
            "the unchanged text file is not searchable after the rebuild",
        )
    finally:
        db.close()


def check_threads(report: CheckReport, threads_db: Path) -> None:
    """The thread, its messages and the saved setting survive this build's migrations."""
    if not report.expect(threads_db.is_file(), f"{threads_db} is missing"):
        return
    try:
        with contextlib.closing(sqlite3.connect(f"file:{threads_db}?mode=ro", uri=True)) as conn:
            thread = conn.execute(
                "SELECT title, user_id FROM threads WHERE id = ?", (THREAD_ID,)
            ).fetchone()
            messages = conn.execute(
                "SELECT id, role, content FROM messages WHERE thread_id = ? ORDER BY created_at",
                (THREAD_ID,),
            ).fetchall()
            setting = conn.execute(
                "SELECT value FROM app_settings WHERE key = ?", (SETTING_KEY,)
            ).fetchone()
    except sqlite3.Error as exc:
        report.expect(False, f"threads.db cannot be read after the migrations: {exc}")
        return
    report.expect(thread == (THREAD_TITLE, USER_ID), f"the stored thread is gone: {thread!r}")
    report.expect(
        [tuple(m) for m in messages] == [tuple(m) for m in MESSAGES],
        f"the thread's messages changed: {len(messages)} of {len(MESSAGES)} left",
    )
    report.expect(
        setting == (SETTING_VALUE,), f"the saved setting {SETTING_KEY} is gone: {setting!r}"
    )
    if not report.problems:
        report.notes.append("threads.db keeps the thread, its messages and the saved setting")


# --- run: both sides from git -------------------------------------------------------------------


def _run(command: list[str], *, cwd: Path, env: dict[str, str] | None = None) -> str:
    logger.info("$ %s  (in %s)", " ".join(command), cwd)
    completed = subprocess.run(
        command, cwd=cwd, env=env, check=False, text=True, encoding="utf-8", capture_output=True
    )
    if completed.returncode != 0:
        sys.stderr.write(completed.stdout + completed.stderr)
        raise UpdateCheckError(f"{command[0]} exited {completed.returncode}: {' '.join(command)}")
    return completed.stdout


def previous_release(repo: Path) -> str:
    """The newest ``v*`` tag before ``HEAD``."""
    out = _run(["git", "describe", "--tags", "--abbrev=0", "--match", "v[0-9]*", "HEAD^"], cwd=repo)
    return out.strip()


def _venv_python(checkout: Path) -> Path:
    scripts = "Scripts" if os.name == "nt" else "bin"
    suffix = ".exe" if os.name == "nt" else ""
    return checkout / ".venv" / scripts / f"python{suffix}"


def _child_env(data_dir: Path, corpus: Path, checkout: Path) -> dict[str, str]:
    """The environment of one side: its own checkout as ``POLDER_ROOT``, the shared folders."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "POLDER_ROOT", "POLDER_PROFILE"}
        and not k.startswith("POLDER_FILESYSTEM_CONFIG")
    }
    env.update(
        POLDER_ROOT=str(checkout),
        POLDER_DATA_DIR=str(data_dir),
        POLDER_FILESYSTEM_ROOT=str(corpus),
        HF_HUB_OFFLINE="1",
        PYTHONUTF8="1",
    )
    return env


def _migrate(checkout: Path, env: dict[str, str]) -> None:
    """Apply the gateway's migrations of ``checkout`` to ``<data>/db/threads.db``."""
    _run(["pnpm", "--filter", "@polder-ai/api", "run", "migration:run"], cwd=checkout, env=env)


def run(previous: str | None, work: Path, *, gateway: bool) -> None:
    """Seed a data folder with the previous release's code, then check it with this checkout."""
    ref = previous or previous_release(REPO_ROOT)
    work.mkdir(parents=True, exist_ok=True)
    old = work / "previous"
    data_dir = work / "data"
    corpus = work / "corpus"
    threads_db = data_dir / "db" / "threads.db" if gateway else None
    old_env = _child_env(data_dir, corpus, old)
    new_env = _child_env(data_dir, corpus, REPO_ROOT)
    script = str(Path(__file__).resolve())
    logger.info("update check: %s -> this checkout", ref)
    _run(["git", "worktree", "add", "--detach", str(old), ref], cwd=REPO_ROOT)
    try:
        _run(["uv", "sync", "--all-packages", "--locked"], cwd=old, env=old_env)
        if threads_db is not None:
            _run(
                ["pnpm", "install", "--frozen-lockfile", "--filter", "@polder-ai/api..."],
                cwd=old,
                env=old_env,
            )
            threads_db.parent.mkdir(parents=True, exist_ok=True)
            _migrate(old, old_env)
        seed_args = ["seed", "--data-dir", str(data_dir), "--corpus", str(corpus)]
        if threads_db is not None:
            seed_args += ["--threads-db", str(threads_db)]
        _run([str(_venv_python(old)), "-I", script, *seed_args], cwd=old, env=old_env)

        if threads_db is not None:
            _migrate(REPO_ROOT, new_env)
        check_args = ["check", "--data-dir", str(data_dir), "--corpus", str(corpus)]
        if threads_db is not None:
            check_args += ["--threads-db", str(threads_db)]
        out = _run(
            [str(_venv_python(REPO_ROOT)), "-I", script, *check_args], cwd=REPO_ROOT, env=new_env
        )
        sys.stdout.write(out)
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(old)], cwd=REPO_ROOT, check=False
        )


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point; see the module docstring."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("seed", "check"):
        side = sub.add_parser(name)
        side.add_argument("--data-dir", type=Path, required=True)
        side.add_argument("--corpus", type=Path, required=True)
        side.add_argument("--threads-db", type=Path)
    both = sub.add_parser("run")
    both.add_argument("--previous", help="git ref of the previous release (default: newest tag)")
    both.add_argument("--work", type=Path, help="working folder (default: a temporary one)")
    both.add_argument("--no-gateway", action="store_true", help="leave threads.db out")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s", stream=sys.stdout)
    try:
        if args.command == "seed":
            seed(args.data_dir, args.corpus, args.threads_db)
        elif args.command == "check":
            check(args.data_dir, args.corpus, args.threads_db)
        elif args.work is not None:
            run(args.previous, args.work, gateway=not args.no_gateway)
        else:
            with tempfile.TemporaryDirectory(prefix="polder-update-") as tmp:
                run(args.previous, Path(tmp), gateway=not args.no_gateway)
    except UpdateCheckError as exc:
        print(f"update check failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
