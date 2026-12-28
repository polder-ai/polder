"""SQLite storage layer for the filesystem agent.

Conventions:
- WAL mode, shared connection guarded by a threading.Lock
- idempotent migrations via PRAGMA table_info introspection
- ``embedded_text_hash = NULL`` is the "dirty, needs re-embed" sentinel
- one previous generation per file is archived in ``file_versions`` for rollback

Schema overview:
    files             — one row per discovered file: content state + all version axes
    file_versions     — previous generation(s) per file (rollback depth from config)
    potential_domains — LLM-suggested domains outside the configured taxonomy
    pipeline_runs     — run administration with partition counters
    media             — one row per harvested image (PK = sha256 of the bytes)
    media_refs        — which file an image came from (ref_kind 'file', ref_id abspath)
"""

import hashlib
import logging
import re
import sqlite3
import threading
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path

from polder_agent_filesystem.pipeline.versioning import CLASSIFICATION_VERSION
from polder_sdk.runfile import pid_alive as _pid_alive

logger = logging.getLogger("filesystem.storage")

#: Media bookkeeping, shared with the project databases (projects/store.py).
MEDIA_SCHEMA = """
-- Harvested embedded images. The bytes live in the content-addressed
-- store on disk (polder_sdk.mediastore, data/media/); these
-- tables only carry the bookkeeping, so a media_id is stable across re-ingests
-- and an image shared by ten documents is stored once with ten refs.
CREATE TABLE IF NOT EXISTS media (
    media_id  TEXT PRIMARY KEY,   -- sha256 of the image bytes
    ext       TEXT NOT NULL,
    mime      TEXT NOT NULL,
    byte_size INTEGER NOT NULL,
    width INTEGER, height INTEGER,
    ocr_text  TEXT NOT NULL DEFAULT '',
    caption   TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media_refs (
    media_id  TEXT NOT NULL,
    ref_kind  TEXT NOT NULL,   -- 'file' for this agent ('page'/'issue' elsewhere)
    ref_id    TEXT NOT NULL,   -- abspath of the source file (project databases: document id)
    file_name TEXT NOT NULL,
    position  INTEGER,
    UNIQUE(media_id, ref_kind, ref_id, file_name)
);

CREATE INDEX IF NOT EXISTS idx_media_refs_ref ON media_refs(ref_kind, ref_id);
"""

SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    root_key TEXT NOT NULL,
    relpath TEXT NOT NULL,
    abspath TEXT NOT NULL UNIQUE,
    extension TEXT NOT NULL,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    mtime REAL NOT NULL DEFAULT 0,
    file_created REAL,
    content_hash TEXT,
    full_text TEXT,
    text_hash TEXT,
    parser_version INTEGER,
    parsed_at TEXT,
    domain TEXT,
    prev_domain TEXT,
    domain_confidence REAL,
    classification_version INTEGER,
    classification_input_hash TEXT,
    classified_at TEXT,
    -- Runs in a row in which the classifier failed on this file (an unreachable server does
    -- not count); NULL after a classification or a new parse.
    classification_attempts INTEGER,
    -- 1 when the last parse left out pages or pictures because OCR was not available.
    ocr_missing INTEGER,
    embedding_version INTEGER,
    embedded_text_hash TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    error_message TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS file_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    full_text TEXT,
    text_hash TEXT,
    domain TEXT,
    domain_confidence REAL,
    parser_version INTEGER,
    classification_version INTEGER,
    archived_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS potential_domains (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
    suggested_domain TEXT NOT NULL,
    confidence REAL,
    rationale TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pipeline_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    files_scanned INTEGER DEFAULT 0,
    files_new INTEGER DEFAULT 0,
    files_changed INTEGER DEFAULT 0,
    files_resumed INTEGER DEFAULT 0,
    files_skipped INTEGER DEFAULT 0,
    files_missing INTEGER DEFAULT 0,
    files_failed INTEGER DEFAULT 0,
    files_unclassified INTEGER, -- left for the classifier; NULL while running and in old rows
    error_message TEXT,
    -- Live progress, readable by any process (WAL): see pipeline/progress.py.
    phase TEXT,                -- scan | parse | classify | embed; NULL once ended
    files_done INTEGER,
    files_total INTEGER,
    pid INTEGER,               -- process responsible right now (pipeline, then rebuild)
    rebuild_status TEXT        -- NULL (no rebuild follows) | pending | running | done
                               -- | failed | interrupted
);

-- Small facts the agent remembers between runs (key -> text), e.g. how .doc/.xls were read.
CREATE TABLE IF NOT EXISTS agent_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_files_root ON files(root_key);
CREATE INDEX IF NOT EXISTS idx_files_domain ON files(domain, status);
CREATE INDEX IF NOT EXISTS idx_files_embed ON files(embedding_version, domain);
CREATE INDEX IF NOT EXISTS idx_versions_file ON file_versions(file_id, archived_at);
CREATE INDEX IF NOT EXISTS idx_potential_domain ON potential_domains(suggested_domain);
"""
    + MEDIA_SCHEMA
)


#: Columns added to pipeline_runs after its first release, with their SQL type.
_PIPELINE_RUN_COLUMNS = (
    ("phase", "TEXT"),
    ("files_done", "INTEGER"),
    ("files_total", "INTEGER"),
    ("pid", "INTEGER"),
    ("rebuild_status", "TEXT"),
    ("files_unclassified", "INTEGER"),
)

#: ``PRAGMA user_version`` once the data migrations below have run. A database opened at a lower
#: version runs the missing ones once, in the transaction that records the new version.
_DATA_VERSION = 1

#: Longest error_message a pipeline_runs row keeps: a short reason, never a traceback.
RUN_ERROR_MAX_CHARS = 500

#: error_message of a run whose process ended without recording an outcome.
INTERRUPTED_REASON = (
    "The indexing process stopped before it finished (it was stopped, crashed, "
    "or the computer shut down)."
)


#: ``user:password@`` in a URL (``scheme://user:password@host``), kept out of a stored reason.
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@")


def redact_url_credentials(text: str) -> str:
    """``text`` with the user info of every URL in it replaced by ``***``."""
    return _URL_USERINFO.sub(r"\1***@", text)


def _short_error(message: str | None) -> str | None:
    """First line of ``message``, without URL credentials, capped; None for an empty message.

    The result is shown to administrators in the web app (GET /status ``index.run.error``).
    """
    if not message:
        return None
    first = redact_url_credentials((message.strip().splitlines() or [""])[0].strip())
    return first[:RUN_ERROR_MAX_CHARS] or None


# SQLite's default SQLITE_MAX_VARIABLE_NUMBER is 999 on older builds; stay
# under it when expanding an IN (...) list instead of assuming a modern one.
_MAX_SQL_VARIABLES = 900


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def compute_text_hash(text: str) -> str:
    """SHA256 of extracted text — re-embed trigger on change."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_file_hash(path: str | Path, chunk_size: int = 1 << 20) -> str:
    """SHA256 of raw file bytes — content-change detection."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(chunk_size):
            h.update(chunk)
    return h.hexdigest()


class Database:
    """SQLite wrapper. Thread-safe via a single lock-guarded connection."""

    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        self.read_only = False
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()

    def initialize(self, read_only: bool = False) -> None:
        """Open the database, creating and migrating the schema.

        With ``read_only=True`` the file is opened through a
        ``file:...?mode=ro`` URI and BOTH the schema script and the migrations
        are skipped, so nothing is written — not even the journal-mode pragma.
        That is what --dry-run uses: producing a partition report must leave
        the database file byte-identical, however large it is (a rewrite would
        dirty backups, file sync, or version control that tracks the file).

        Caveat: SQLite reads a WAL database read-only only when the -shm/-wal
        pair is either absent (cleanly closed) or accessible. A database left
        behind by a killed pipeline can therefore refuse to open here; that is
        an honest error rather than a silent recovery write.
        """
        self.read_only = read_only
        if read_only:
            if self.db_path == ":memory:":
                raise ValueError(
                    "read_only makes no sense for an in-memory database: "
                    "it would be empty and unwritable"
                )
            # as_uri() percent-encodes spaces and '#'/'?' in the path, which a
            # hand-built "file:" + path string silently mis-parses.
            uri = Path(self.db_path).resolve().as_uri() + "?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            logger.info("Database opened read-only: %s", self.db_path)
            return
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA)
            self._run_migrations()
            self._conn.commit()
        logger.info("Database initialized: %s", self.db_path)

    @property
    def _connection(self) -> sqlite3.Connection:
        """The open connection; fails clearly before initialize() or after close()."""
        if self._conn is None:
            raise RuntimeError(f"database {self.db_path} is not open; call initialize() first")
        return self._conn

    def _run_migrations(self) -> None:
        """Idempotent column additions for databases created by older code."""
        conn = self._connection
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(files)")}
        if "file_created" not in cols:
            conn.execute("ALTER TABLE files ADD COLUMN file_created REAL")
            logger.info("Migration: added files.file_created")
        for name in ("classification_attempts", "ocr_missing"):
            if name in cols:
                continue
            try:
                conn.execute(f"ALTER TABLE files ADD COLUMN {name} INTEGER")
            except sqlite3.OperationalError as e:
                # Another process opening the same old database won the race (see below).
                if "duplicate column" not in str(e).lower():
                    raise
            else:
                logger.info("Migration: added files.%s", name)
        run_cols = {r["name"] for r in conn.execute("PRAGMA table_info(pipeline_runs)")}
        for name, sql_type in _PIPELINE_RUN_COLUMNS:
            if name in run_cols:
                continue
            try:
                conn.execute(f"ALTER TABLE pipeline_runs ADD COLUMN {name} {sql_type}")
            except sqlite3.OperationalError as e:
                # The server and a pipeline process may open an old database at the same
                # moment; the one that loses the race finds the column already there.
                if "duplicate column" not in str(e).lower():
                    raise
            else:
                logger.info("Migration: added pipeline_runs.%s", name)
        # Data migrations scan whole tables, so they run once per database, not on every open:
        # reading the version is a header read. Two processes opening an old database at the
        # same moment may both run them; they are idempotent. initialize() commits the UPDATEs
        # and the new version together (the UPDATE opened the transaction).
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version < 1:
            self._migrate_failed_classifications(conn)
        if version < _DATA_VERSION:
            conn.execute(f"PRAGMA user_version = {_DATA_VERSION:d}")

    @staticmethod
    def _migrate_failed_classifications(conn: sqlite3.Connection) -> None:
        """Make classifications that failed under older code count as not done (issue #260).

        Older code stored a classifier error (an unreachable server, for one) as a final result:
        the fallback domain, confidence 0.0, the current classification version, and an input
        hash that later answered every lookup from the cache. Such a file was never classified
        again until its content changed. In a database older code wrote, confidence 0.0 marks
        exactly those rows: since classification version 11 no successful classification stores
        it (the keyword pre-pass stores 0.9, and a model's confidence is None or in (0, 1]).
        NULLing the version and the input hash makes the next run classify them again, without
        parsing them again. The archived generations get the same treatment, so ``--rollback``
        cannot restore such a result as final.

        Runs once per database (``PRAGMA user_version``): from this code on, a file the
        classifier keeps failing on is stored with confidence 0.0 on purpose
        (``classifier.max_failed_classifications``). Rows with a classification version newer
        than this code's are left alone, as everywhere else.
        """
        cur = conn.execute(
            "UPDATE files SET classification_version = NULL, classification_input_hash = NULL "
            "WHERE domain_confidence = 0 AND classification_version IS NOT NULL "
            "AND classification_version <= ?",
            (CLASSIFICATION_VERSION,),
        )
        archived = conn.execute(
            "UPDATE file_versions SET classification_version = NULL "
            "WHERE domain_confidence = 0 AND classification_version IS NOT NULL "
            "AND classification_version <= ?",
            (CLASSIFICATION_VERSION,),
        )
        if cur.rowcount or archived.rowcount:
            logger.info(
                "Migration: %d documents (and %d archived generations) whose classification "
                "failed are classified again on the next run",
                cur.rowcount,
                archived.rowcount,
            )

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            conn = self._connection
            cur = conn.execute(sql, params)
            conn.commit()
            return cur

    def _query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._connection.execute(sql, params).fetchall()

    # --- Partition support -------------------------------------------------

    def get_files_index(self) -> dict[str, dict]:
        """Bulk-load partition state for all files, keyed by abspath."""
        rows = self._query(
            "SELECT id, abspath, root_key, extension, size_bytes, mtime, file_created, "
            "content_hash, text_hash, parser_version, classification_version, domain, status, "
            "error_message FROM files"
        )
        return {r["abspath"]: dict(r) for r in rows}

    def get_state(self, key: str) -> str | None:
        """A remembered fact (``agent_state``), or None when never stored.

        A database opened read-only may predate the table; that reads as "never stored".
        """
        try:
            rows = self._query("SELECT value FROM agent_state WHERE key = ?", (key,))
        except sqlite3.OperationalError:
            return None
        return rows[0]["value"] if rows else None

    def set_state(self, key: str, value: str) -> None:
        """Remember a fact until the next change."""
        self._execute(
            "INSERT INTO agent_state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def forget_parser_versions(self, extension: str) -> int:
        """Make every stored file of one extension count as never parsed (needs_reparse).

        Used when the way a format is read changed without a parser version bump (the
        LibreOffice switch, issue #356): the next run parses these files again, the unsupported
        and failed ones too, and archives the text they had as a generation. Returns the number
        of rows changed.
        """
        cur = self._execute(
            "UPDATE files SET parser_version = NULL "
            "WHERE extension = ? AND parser_version IS NOT NULL",
            (extension,),
        )
        return cur.rowcount

    def files_to_read_with_ocr(
        self, extensions: Iterable[str], messages: Iterable[str], off_since: str | None = None
    ) -> set[int]:
        """Ids of the files that OCR may read better than the last run without OCR did.

        Files of ``extensions`` that failed with one of ``messages`` (a scan, or no text found),
        files with text whose last parse left out scanned pages or pictures (``ocr_missing``), and
        files with an image that has no text yet. A missing file counts too, unless it failed: it
        is read again when it is back.

        ``off_since`` is when OCR was switched off after it had been on. A file with an image that
        was parsed since then counts too, whatever ``media`` holds: that text can come from
        another file or an earlier reading, and this file then has at most the first characters
        of it (the image marker), not the text itself.
        """
        exts, texts = tuple(extensions), tuple(messages)
        # A dry run opens the database as it is, perhaps from before this column. Every file in it
        # then has an older parser version, and is read again for that.
        columns = {r["name"] for r in self._query("PRAGMA table_info(files)")}
        left_out = (
            "UNION SELECT id FROM files WHERE status IN ('active', 'missing') AND ocr_missing = 1 "
            if "ocr_missing" in columns
            else ""
        )
        rows = self._query(
            "SELECT id FROM files WHERE status = 'error' "
            f"AND extension IN ({', '.join('?' * len(exts))}) "
            f"AND error_message IN ({', '.join('?' * len(texts))}) {left_out}"
            "UNION SELECT f.id FROM files f "
            "JOIN media_refs r ON r.ref_kind = 'file' AND r.ref_id = f.abspath "
            "JOIN media m ON m.media_id = r.media_id "
            "WHERE f.status IN ('active', 'missing') AND (m.ocr_text = '' OR f.parsed_at >= ?)",
            (*exts, *texts, off_since),
        )
        return {int(r["id"]) for r in rows}

    def files_read_with_ocr(self) -> set[int]:
        """Ids of the files with text from OCR: of a whole page or picture, or of an image."""
        rows = self._query(
            "SELECT id FROM files WHERE status IN ('active', 'missing') "
            "AND full_text LIKE '% (OCR)]%' "
            "UNION SELECT f.id FROM files f "
            "JOIN media_refs r ON r.ref_kind = 'file' AND r.ref_id = f.abspath "
            "JOIN media m ON m.media_id = r.media_id "
            "WHERE f.status IN ('active', 'missing') AND m.ocr_text != ''"
        )
        return {int(r["id"]) for r in rows}

    def forget_parser_versions_of(self, file_ids: Iterable[int]) -> None:
        """As :meth:`forget_parser_versions`, for the files with these ids (the OCR switch)."""
        with self._lock:
            conn = self._connection
            conn.executemany(
                "UPDATE files SET parser_version = NULL WHERE id = ?",
                [(file_id,) for file_id in file_ids],
            )
            conn.commit()

    def reactivate_files(self, files: list[tuple[int, str, str]], *, activate: bool = True) -> None:
        """Re-home 'missing' rows whose file is present again, and set them 'active'.

        ``files`` holds ``(file_id, root_key, relpath)`` as scanned now: the file may be back
        under another root, and mark_missing only looks at the rows of the root it scans, so a
        row left under the old key would never go missing again. ``activate=False`` only
        re-homes, for rows that the parse step settles.

        Only rows still 'missing', or made 'active' by touch_file in the same partition,
        change. Text and embedding columns stay as they are: a rebuild while the file was
        away reset its embedding columns, so get_domains_needing_embedding picks it up again;
        without one its chunks never left the shard.
        """
        now = _now_iso()
        with self._lock:
            conn = self._connection
            conn.executemany(
                "UPDATE files SET status = CASE WHEN ? THEN 'active' ELSE status END, "
                "root_key = ?, relpath = ?, last_seen_at = ? "
                "WHERE id = ? AND status IN ('missing', 'active')",
                [(activate, root_key, relpath, now, fid) for fid, root_key, relpath in files],
            )
            conn.commit()

    def rehome_files(self, files: list[tuple[int, str, str]]) -> None:
        """Move rows to the root key and relpath they were scanned under now; status stays.

        ``files`` holds ``(file_id, root_key, relpath)``. For present files whose row still
        carries the key of a root that is no longer configured (removed, or its key renamed):
        mark_missing only looks at the keys it scans, so a row left under the old key would never
        go missing when its file is deleted later.
        """
        now = _now_iso()
        with self._lock:
            conn = self._connection
            conn.executemany(
                "UPDATE files SET root_key = ?, relpath = ?, last_seen_at = ? WHERE id = ?",
                [(root_key, relpath, now, fid) for fid, root_key, relpath in files],
            )
            conn.commit()

    # --- File lifecycle -----------------------------------------------------

    def insert_file(self, sf, content_hash: str, status: str = "active") -> int:
        """Insert a newly discovered file (no text/classification yet)."""
        now = _now_iso()
        cur = self._execute(
            "INSERT INTO files (root_key, relpath, abspath, extension, size_bytes, "
            "mtime, file_created, content_hash, status, first_seen_at, last_seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                sf.root_key,
                sf.relpath,
                sf.abspath,
                sf.extension,
                sf.size_bytes,
                sf.mtime,
                sf.created,
                content_hash,
                status,
                now,
                now,
            ),
        )
        assert cur.lastrowid is not None  # always set after a successful INSERT
        return cur.lastrowid

    def mark_oversized(self, file_id: int, message: str, sf=None) -> None:
        """Flag a file the scanner found but deliberately did not parse.

        Distinct from 'error' (a parse that genuinely failed) and from
        'missing' (a file that left the corpus): an oversized file is present
        and healthy, we simply chose not to read it. Keeping its own status
        makes 'what did we skip for size?' a query instead of a log grep, so
        raising the cap later is an informed decision. full_text is cleared so
        a file that GREW past the cap stops answering from stale text, and its
        image refs go with it, so /media stops serving them for this file.
        """
        with self._lock:
            conn = self._connection
            try:
                if sf is not None:
                    conn.execute(
                        "UPDATE files SET status = 'oversized', error_message = ?, "
                        "full_text = NULL, text_hash = NULL, embedded_text_hash = NULL, "
                        "size_bytes = ?, mtime = ?, last_seen_at = ? WHERE id = ?",
                        (message[:1000], sf.size_bytes, sf.mtime, _now_iso(), file_id),
                    )
                else:
                    conn.execute(
                        "UPDATE files SET status = 'oversized', error_message = ?, "
                        "full_text = NULL, text_hash = NULL, embedded_text_hash = NULL, "
                        "last_seen_at = ? WHERE id = ?",
                        (message[:1000], _now_iso(), file_id),
                    )
                self._delete_media_refs(conn, file_id)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    @staticmethod
    def _delete_media_refs(conn: sqlite3.Connection, file_id: int) -> None:
        """Drop the image refs of one file (its media rows stay: other files may share them)."""
        row = conn.execute("SELECT abspath FROM files WHERE id = ?", (file_id,)).fetchone()
        if row:
            conn.execute(
                "DELETE FROM media_refs WHERE ref_kind = 'file' AND ref_id = ?",
                (row["abspath"],),
            )

    def mark_unsupported(
        self,
        file_id: int,
        message: str,
        parser_version: int,
        size_bytes: int,
        mtime: float,
        content_hash: str,
    ) -> str | None:
        """Flag a file whose format Polder does not read (encrypted, Word 95, RTF, ...).

        Distinct from 'error' (a parse that failed, see mark_error) and from
        'oversized' (we chose not to read it): the file is intact but unreadable
        by the built-in readers, so retrying it is pointless until the file or
        the parser changes. That is
        why the parser version, size, mtime and hash are stored here, exactly as
        for a parsed file: the partition then skips the file until one of them
        moves.

        The text goes (full_text, text_hash, embedded_text_hash) so a file that
        used to parse stops answering from stale text. The archived generations
        go with it (like an oversized file, which is never archived): a file that
        was readable and is now password-protected must not leave its old text in
        file_versions, where nothing would ever delete it and ``--rollback`` could
        put it back. The images the file yielded before (the LibreOffice route
        harvests them) stop being its own too: its media_refs go, so /v1/media/{id}
        stops serving them for this file. When the file had been
        embedded, its domain is also copied to prev_domain: that marker is what
        puts the shard on the rebuild list (get_domains_needing_embedding) and
        forces a full rebuild (domain_needs_full_rebuild), because a FAISS flat
        index has no point-delete. Returns that domain (None when no shard held
        the file) so the caller can report it as touched.

        All of it is one transaction: a failure halfway leaves the file as it
        was, never marked unsupported with its old text still archived.
        """
        return self._mark_without_text(
            file_id,
            "unsupported",
            message,
            parser_version,
            size_bytes,
            mtime,
            content_hash,
            drop_generations=True,
        )

    def mark_error(
        self,
        file_id: int,
        message: str,
        parser_version: int,
        size_bytes: int,
        mtime: float,
        content_hash: str,
    ) -> str | None:
        """Flag a file whose parse failed: an error, no text, or a parse that was stopped.

        Stored like an unsupported file (issue #244): with the parser version, size, mtime and
        hash, so the partition does not parse the unchanged file again on every run. A file
        that hangs a parser or runs out of memory would otherwise cost its full limit on each
        run. It is parsed again once the file or its parser version changes, or with
        ``polder-filesystem-pipeline --retry-failed``. ``content_hash`` may be empty (a new file
        whose parse process was stopped before it reported one); any later change of size or
        mtime then counts as a change.

        Its text and image refs go, and a shard that held it is put on the rebuild list, as in
        mark_unsupported: a file that changed and then failed must not keep answering from its
        old text. The archived generations stay (``--rollback``): a failure says nothing about
        the old text, and the caller archives the current text first (the orchestrator does,
        for a changed file and a parser version bump), so rollback_file can restore it.
        Returns the stale domain, or None.
        """
        return self._mark_without_text(
            file_id,
            "error",
            message,
            parser_version,
            size_bytes,
            mtime,
            content_hash,
            drop_generations=False,
        )

    def _mark_without_text(
        self,
        file_id: int,
        status: str,
        message: str,
        parser_version: int,
        size_bytes: int,
        mtime: float,
        content_hash: str,
        *,
        drop_generations: bool,
    ) -> str | None:
        """The one transaction behind mark_unsupported and mark_error."""
        now = _now_iso()
        with self._lock:
            conn = self._connection
            try:
                row = conn.execute(
                    "SELECT domain, embedding_version FROM files WHERE id = ?",
                    (file_id,),
                ).fetchone()
                stale = None
                if row and row["domain"] and row["embedding_version"] is not None:
                    stale = row["domain"]
                conn.execute(
                    "UPDATE files SET status = ?, error_message = ?, "
                    "full_text = NULL, text_hash = NULL, embedded_text_hash = NULL, "
                    "prev_domain = COALESCE(?, prev_domain), parser_version = ?, "
                    "parsed_at = ?, size_bytes = ?, mtime = ?, content_hash = ?, "
                    "last_seen_at = ? WHERE id = ?",
                    (
                        status,
                        message[:1000],
                        stale,
                        parser_version,
                        now,
                        size_bytes,
                        mtime,
                        content_hash,
                        now,
                        file_id,
                    ),
                )
                if drop_generations:
                    conn.execute("DELETE FROM file_versions WHERE file_id = ?", (file_id,))
                self._delete_media_refs(conn, file_id)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return stale

    def touch_file(self, file_id: int, mtime: float) -> None:
        """Refresh last_seen/mtime for an unchanged file (touch-only edit).

        An unsupported or failed file keeps its status: it has no text, so
        calling it 'active' would leave an empty row that no run ever looks at again.
        """
        self._execute(
            "UPDATE files SET last_seen_at = ?, mtime = ?, "
            "status = CASE WHEN status IN ('unsupported', 'error') THEN status "
            "ELSE 'active' END "
            "WHERE id = ?",
            (_now_iso(), mtime, file_id),
        )

    def set_file_created(self, file_id: int, created: float) -> None:
        """Backfill the creation timestamp for rows from pre-migration runs."""
        self._execute(
            "UPDATE files SET file_created = ? WHERE id = ?",
            (created, file_id),
        )

    def archive_generation(self, file_id: int, keep: int = 1) -> None:
        """Copy the current parse/classify state into file_versions.

        Keeps at most ``keep`` previous generations per file (older rows are
        pruned). Called BEFORE overwriting a file's text or classification.

        A file that was never classified, or whose classification is pending (the classifier
        could not be reached or failed, see mark_classification_pending), is not a generation to
        roll back to: archiving it would prune the last real generation instead. Nothing is
        archived then.
        """
        row = self._query(
            "SELECT full_text, text_hash, domain, domain_confidence, parser_version, "
            "classification_version FROM files WHERE id = ?",
            (file_id,),
        )
        if not row or row[0]["full_text"] is None:
            return  # nothing processed yet — nothing to archive
        if row[0]["classification_version"] is None:
            return  # parsed but not classified: not a complete generation
        r = row[0]
        self._execute(
            "INSERT INTO file_versions (file_id, full_text, text_hash, domain, "
            "domain_confidence, parser_version, classification_version, archived_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                file_id,
                r["full_text"],
                r["text_hash"],
                r["domain"],
                r["domain_confidence"],
                r["parser_version"],
                r["classification_version"],
                _now_iso(),
            ),
        )
        self._execute(
            "DELETE FROM file_versions WHERE file_id = ? AND id NOT IN ("
            "  SELECT id FROM file_versions WHERE file_id = ? "
            "  ORDER BY archived_at DESC, id DESC LIMIT ?)",
            (file_id, file_id, keep),
        )

    def update_after_parse(
        self,
        file_id: int,
        full_text: str,
        parser_version: int | None,
        size_bytes: int,
        mtime: float,
        content_hash: str,
        *,
        ocr_missing: bool = False,
    ) -> None:
        """Store parse output; nulls the embed sentinel so re-embed triggers.

        ``ocr_missing``: the text lacks what only OCR can read, see :meth:`files_to_read_with_ocr`.

        New text starts with no failed classification attempts, and with no classification
        version (issue #400): the new hash and the reset are one UPDATE, so a run that ends
        between parse and classify (a crash, a stop) cannot leave the new hash next to the old
        classification, which would make the next run skip the file with its old domain. The
        next run classifies it again (``needs_reclassify``). The domain stays until then (its
        shard keeps serving the file), and so does the input hash: the classifier's cache
        answers without a model call when the text the classifier sees did not change.
        """
        self._execute(
            "UPDATE files SET full_text = ?, text_hash = ?, parser_version = ?, "
            "parsed_at = ?, size_bytes = ?, mtime = ?, content_hash = ?, "
            "embedded_text_hash = NULL, status = 'active', error_message = NULL, "
            "classification_attempts = NULL, classification_version = NULL, "
            "ocr_missing = ?, last_seen_at = ? WHERE id = ?",
            (
                full_text,
                compute_text_hash(full_text),
                parser_version,
                _now_iso(),
                size_bytes,
                mtime,
                content_hash,
                int(ocr_missing),
                _now_iso(),
                file_id,
            ),
        )

    def update_after_classify(self, file_id: int, result, classification_version: int) -> None:
        """Store classification output; tracks the old domain for shard cleanup.

        On a domain move the embed sentinel is nulled too (mirrors
        rollback_file): prev_domain only flags the OLD shard for cleanup,
        while a NULL embedded_text_hash is what makes the NEW domain show up
        in get_domains_needing_embedding / get_files_to_embed_for_domain.
        Without it a moved file's chunks silently end up in no shard at all
        once finalize_domain_rebuild clears prev_domain.
        """
        old = self._query("SELECT domain FROM files WHERE id = ?", (file_id,))
        old_domain = old[0]["domain"] if old else None
        prev = old_domain if (old_domain and old_domain != result.domain) else None
        self._execute(
            "UPDATE files SET domain = ?, prev_domain = COALESCE(?, prev_domain), "
            "domain_confidence = ?, classification_version = ?, "
            "classification_input_hash = ?, classified_at = ?, classification_attempts = NULL, "
            "embedded_text_hash = CASE WHEN ? THEN NULL ELSE embedded_text_hash END "
            "WHERE id = ?",
            (
                result.domain,
                prev,
                result.confidence,
                classification_version,
                result.input_hash,
                _now_iso(),
                1 if prev else 0,
                file_id,
            ),
        )

    def mark_classification_pending(self, file_id: int, fallback_domain: str) -> str:
        """Record that a file could not be classified this run; return the domain it is in.

        The file keeps the domain it had (its old shard keeps serving it); a file that never
        had one goes to ``fallback_domain``, so it is searchable meanwhile. The classification
        version and input hash are NULLed, so the next run classifies it again
        (``needs_reclassify``) and no later lookup takes the missing answer from the cache. The
        text and the embed sentinel are left alone: the next run reuses the stored text.
        """
        self._execute(
            "UPDATE files SET domain = COALESCE(domain, ?), "
            "classification_version = NULL, classification_input_hash = NULL WHERE id = ?",
            (fallback_domain, file_id),
        )
        rows = self._query("SELECT domain FROM files WHERE id = ?", (file_id,))
        return str(rows[0]["domain"]) if rows and rows[0]["domain"] else fallback_domain

    def record_classification_failure(self, file_id: int) -> int:
        """Count a run in which the classifier failed on this file; return the count so far.

        Only for a server that answered with an error: an unreachable server says nothing about
        the file. Reset by update_after_classify and update_after_parse.
        """
        self._execute(
            "UPDATE files SET classification_attempts = COALESCE(classification_attempts, 0) + 1 "
            "WHERE id = ?",
            (file_id,),
        )
        rows = self._query("SELECT classification_attempts FROM files WHERE id = ?", (file_id,))
        return int(rows[0]["classification_attempts"] or 0) if rows else 0

    def mark_missing(self, root_key: str, seen_abspaths: set[str]) -> list[str]:
        """Mark active rows of a root not present in this scan as missing.

        Returns the affected domains (their shards contain stale chunks).
        """
        rows = self._query(
            "SELECT id, abspath, domain FROM files "
            "WHERE root_key = ? "
            "AND status IN ('active', 'error', 'oversized', 'unsupported')",
            (root_key,),
        )
        affected: set[str] = set()
        for r in rows:
            if r["abspath"] not in seen_abspaths:
                self._execute(
                    "UPDATE files SET status = 'missing' WHERE id = ?",
                    (r["id"],),
                )
                if r["domain"]:
                    affected.add(r["domain"])
        return sorted(affected)

    def mark_missing_outside_roots(self, root_keys: set[str], seen_abspaths: set[str]) -> list[str]:
        """Mark rows under a root key not in ``root_keys`` as missing, unless seen in this scan.

        The counterpart of mark_missing for roots that left the configuration (removed, or the
        key renamed). ``root_keys`` must be every configured key, scanned or not, so a disabled
        or unreachable root never loses its rows here. Returns the affected domains.
        """
        if not root_keys:
            raise ValueError("root_keys must not be empty")
        placeholders = ",".join("?" * len(root_keys))
        rows = self._query(
            "SELECT id, abspath, domain FROM files "
            f"WHERE root_key NOT IN ({placeholders}) "
            "AND status IN ('active', 'error', 'oversized', 'unsupported')",
            tuple(sorted(root_keys)),
        )
        gone = [r for r in rows if r["abspath"] not in seen_abspaths]
        with self._lock:
            conn = self._connection
            conn.executemany(
                "UPDATE files SET status = 'missing' WHERE id = ?", [(r["id"],) for r in gone]
            )
            conn.commit()
        return sorted({r["domain"] for r in gone if r["domain"]})

    def get_classification_cache(self, file_id: int) -> tuple[str | None, str | None, float | None]:
        """Return (input_hash, domain, confidence) for the LLM classification cache."""
        rows = self._query(
            "SELECT classification_input_hash, domain, domain_confidence FROM files WHERE id = ?",
            (file_id,),
        )
        if not rows:
            return None, None, None
        r = rows[0]
        return r["classification_input_hash"], r["domain"], r["domain_confidence"]

    def get_full_text(self, file_id: int) -> str | None:
        rows = self._query("SELECT full_text FROM files WHERE id = ?", (file_id,))
        return rows[0]["full_text"] if rows else None

    # --- Media (harvested embedded images) ------------------------------------

    def upsert_media_for_file(self, abspath: str, items: list[dict]) -> None:
        """Store the images harvested from one file and re-point its refs.

        Called from the main process after a successful parse: the worker
        already wrote the bytes (idempotent on sha256), this only records them.
        Refs for this file are REPLACED, so a document that lost an image
        between two runs stops claiming it — the media row itself stays, it may
        still be referenced by other documents.
        """
        with self._lock:
            conn = self._connection
            conn.execute(
                "DELETE FROM media_refs WHERE ref_kind = 'file' AND ref_id = ?",
                (abspath,),
            )
            now = _now_iso()
            for item in items:
                media_id = item.get("media_id")
                if not media_id:
                    continue
                # COALESCE on the existing row: a second document harvesting the
                # same image must not blank an ocr_text/caption already there.
                conn.execute(
                    "INSERT INTO media (media_id, ext, mime, byte_size, width, "
                    "height, ocr_text, caption, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, '', ?) "
                    "ON CONFLICT(media_id) DO UPDATE SET "
                    "  ocr_text = CASE WHEN excluded.ocr_text != '' "
                    "                  THEN excluded.ocr_text ELSE media.ocr_text END, "
                    "  width = COALESCE(excluded.width, media.width), "
                    "  height = COALESCE(excluded.height, media.height)",
                    (
                        media_id,
                        item.get("ext", ""),
                        item.get("mime", ""),
                        int(item.get("byte_size") or 0),
                        item.get("width"),
                        item.get("height"),
                        item.get("ocr_text") or "",
                        now,
                    ),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO media_refs (media_id, ref_kind, ref_id, "
                    "file_name, position) VALUES (?, 'file', ?, ?, ?)",
                    (media_id, abspath, item.get("file_name", ""), item.get("position")),
                )
            conn.commit()

    def get_media_for_file(self, abspath: str) -> list[dict]:
        """Images harvested from one file, in document order."""
        rows = self._query(
            "SELECT m.media_id, m.ext, m.mime, m.byte_size, m.width, m.height, "
            "       m.ocr_text, m.caption, r.file_name, r.position "
            "FROM media_refs r JOIN media m ON m.media_id = r.media_id "
            "WHERE r.ref_kind = 'file' AND r.ref_id = ? "
            "ORDER BY r.position, r.file_name",
            (abspath,),
        )
        return [dict(r) for r in rows]

    def get_media(self, media_id: str) -> dict | None:
        """One media row by id (the /media endpoint's content-type source)."""
        rows = self._query("SELECT * FROM media WHERE media_id = ?", (media_id,))
        return dict(rows[0]) if rows else None

    def count_media_refs(self, media_ids: Iterable[str]) -> dict[str, int]:
        """How many distinct sources reference each of these images.

        Set-shaped on purpose (rather than one id per call): the boilerplate
        filter runs on the way out of every /search and /ask,
        and one query per image would put ~20 round trips in the latency path
        of each answer. Ids without a single ref are simply absent from the
        result, so the caller reads a missing key as 0.
        """
        ids = [m for m in dict.fromkeys(media_ids) if m]
        counts: dict[str, int] = {}
        for start in range(0, len(ids), _MAX_SQL_VARIABLES):
            batch = ids[start : start + _MAX_SQL_VARIABLES]
            placeholders = ",".join("?" * len(batch))
            rows = self._query(
                "SELECT media_id, COUNT(DISTINCT ref_kind || '|' || ref_id) AS n "
                f"FROM media_refs WHERE media_id IN ({placeholders}) "
                "GROUP BY media_id",
                tuple(batch),
            )
            counts.update({r["media_id"]: int(r["n"]) for r in rows})
        return counts

    # --- Embedding / shard support -------------------------------------------

    def get_files_to_embed_for_domain(self, domain: str, target_version: int) -> list[dict]:
        rows = self._query(
            "SELECT * FROM files WHERE domain = ? AND status = 'active' "
            "AND full_text IS NOT NULL AND full_text != '' "
            "AND (embedding_version IS NULL OR embedding_version < ? "
            "     OR embedded_text_hash IS NULL)",
            (domain, target_version),
        )
        return [dict(r) for r in rows]

    def get_files_with_text_for_domain(self, domain: str) -> list[dict]:
        rows = self._query(
            "SELECT * FROM files WHERE domain = ? AND status = 'active' "
            "AND full_text IS NOT NULL AND full_text != ''",
            (domain,),
        )
        return [dict(r) for r in rows]

    def get_domains_needing_embedding(self, target_version: int) -> list[str]:
        """Domains whose shard is stale: dirty files, moved files, or removals."""
        dirty = self._query(
            "SELECT DISTINCT domain FROM files WHERE domain IS NOT NULL "
            "AND status = 'active' AND full_text IS NOT NULL AND full_text != '' "
            "AND (embedding_version IS NULL OR embedding_version < ? "
            "     OR embedded_text_hash IS NULL)",
            (target_version,),
        )
        moved = self._query(
            "SELECT DISTINCT prev_domain AS domain FROM files WHERE prev_domain IS NOT NULL"
        )
        removed = self._query(
            "SELECT DISTINCT domain FROM files WHERE status = 'missing' "
            "AND domain IS NOT NULL AND embedding_version IS NOT NULL"
        )
        domains = (
            {r["domain"] for r in dirty}
            | {r["domain"] for r in moved}
            | {r["domain"] for r in removed}
        )
        return sorted(d for d in domains if d)

    def domain_needs_full_rebuild(self, domain: str, target_version: int) -> bool:
        """Full rebuild needed when chunks must be REMOVED from the shard
        (text change, file moved to another domain, file deleted) — FAISS
        IndexFlatIP has no point-delete."""
        rows = self._query(
            "SELECT 1 FROM files WHERE domain = ? AND status = 'active' "
            "AND embedding_version IS NOT NULL AND embedded_text_hash IS NULL LIMIT 1",
            (domain,),
        )
        if rows:
            return True
        rows = self._query(
            "SELECT 1 FROM files WHERE prev_domain = ? LIMIT 1",
            (domain,),
        )
        if rows:
            return True
        rows = self._query(
            "SELECT 1 FROM files WHERE domain = ? AND status = 'missing' "
            "AND embedding_version IS NOT NULL LIMIT 1",
            (domain,),
        )
        if rows:
            return True
        rows = self._query(
            "SELECT 1 FROM files WHERE domain = ? AND status = 'active' "
            "AND embedding_version IS NOT NULL AND embedding_version < ? LIMIT 1",
            (domain, target_version),
        )
        return bool(rows)

    def mark_embedded(self, file_id: int, version: int, text_hash: str) -> None:
        self._execute(
            "UPDATE files SET embedding_version = ?, embedded_text_hash = ? WHERE id = ?",
            (version, text_hash, file_id),
        )

    def finalize_domain_rebuild(self, domain: str) -> None:
        """Clear move/removal markers after a successful full shard rebuild."""
        self._execute(
            "UPDATE files SET prev_domain = NULL WHERE prev_domain = ?",
            (domain,),
        )
        self._execute(
            "UPDATE files SET embedding_version = NULL, embedded_text_hash = NULL "
            "WHERE domain = ? AND status IN ('missing', 'unsupported', 'error')",
            (domain,),
        )

    # --- Rollback -------------------------------------------------------------

    def rollback_file(self, file_id: int) -> bool:
        """Restore the newest archived generation for one file.

        Returns True when a generation was restored. The restored row gets a
        NULL embed sentinel so the shard rebuild picks it up; when the domain
        differs, prev_domain is set so the now-stale shard is rebuilt too.
        The classification cache key is cleared: it belongs to the generation
        being replaced, and a later lookup must not pair it with the restored
        domain. A file whose last parse failed (status 'error') becomes 'active'
        again without its error, so the restored text is searchable; any other
        status (a missing file, for one) stays as it is.
        """
        gens = self._query(
            "SELECT * FROM file_versions WHERE file_id = ? "
            "ORDER BY archived_at DESC, id DESC LIMIT 1",
            (file_id,),
        )
        if not gens:
            return False
        g = gens[0]
        cur = self._query("SELECT domain FROM files WHERE id = ?", (file_id,))
        cur_domain = cur[0]["domain"] if cur else None
        prev = cur_domain if (cur_domain and cur_domain != g["domain"]) else None
        self._execute(
            "UPDATE files SET full_text = ?, text_hash = ?, domain = ?, "
            "prev_domain = COALESCE(?, prev_domain), domain_confidence = ?, "
            "parser_version = ?, classification_version = ?, "
            "classification_input_hash = NULL, embedded_text_hash = NULL, "
            "error_message = CASE WHEN status = 'error' THEN NULL ELSE error_message END, "
            "status = CASE WHEN status = 'error' THEN 'active' ELSE status END WHERE id = ?",
            (
                g["full_text"],
                g["text_hash"],
                g["domain"],
                prev,
                g["domain_confidence"],
                g["parser_version"],
                g["classification_version"],
                file_id,
            ),
        )
        self._execute("DELETE FROM file_versions WHERE id = ?", (g["id"],))
        return True

    def get_file_status(self, abspath: str) -> dict | None:
        """The status columns of the file at ``abspath`` (no text), or None without a row.

        For the upload status route: ``status``, ``content_hash``, ``text_hash``,
        ``embedding_version``, ``embedded_text_hash`` and ``error_message``.
        """
        rows = self._query(
            "SELECT status, content_hash, text_hash, embedding_version, embedded_text_hash, "
            "error_message FROM files WHERE abspath = ?",
            (abspath,),
        )
        return dict(rows[0]) if rows else None

    def find_file_ids(
        self, extension: str | None = None, domain: str | None = None, abspath: str | None = None
    ) -> list[int]:
        sql = "SELECT id FROM files WHERE 1=1"
        params: list = []
        if extension:
            sql += " AND extension = ?"
            params.append(extension.lower().lstrip("."))
        if domain:
            sql += " AND domain = ?"
            params.append(domain)
        if abspath:
            sql += " AND abspath = ?"
            params.append(abspath)
        return [r["id"] for r in self._query(sql, tuple(params))]

    # --- Potential domains ------------------------------------------------------

    def add_potential_domain(
        self, file_id: int | None, suggested: str, confidence: float | None, rationale: str
    ) -> None:
        self._execute(
            "INSERT INTO potential_domains (file_id, suggested_domain, confidence, "
            "rationale, created_at) VALUES (?, ?, ?, ?, ?)",
            (file_id, suggested, confidence, rationale[:500], _now_iso()),
        )

    def get_potential_domains_summary(self) -> list[dict]:
        rows = self._query(
            "SELECT suggested_domain, COUNT(*) AS count, AVG(confidence) AS avg_confidence "
            "FROM potential_domains GROUP BY suggested_domain ORDER BY count DESC"
        )
        return [dict(r) for r in rows]

    # --- Pipeline runs --------------------------------------------------------------

    def start_run(
        self, pid: int | None = None, *, pid_alive: Callable[[int], bool] = _pid_alive
    ) -> int:
        """Open a run row in phase ``scan``, owned by process ``pid``.

        Older rows that still claim to be running (or to wait for their index rebuild) while
        their process is gone are closed as ``interrupted`` first, so a killed run cannot
        look busy forever. A row without a pid comes from code that did not record one and
        counts as gone. ``pid_alive`` is injectable for tests.
        """
        with self._lock:
            conn = self._connection
            stale = conn.execute(
                "SELECT id, status, pid FROM pipeline_runs WHERE status = 'running' "
                "OR (status = 'done' AND rebuild_status IN ('pending', 'running'))"
            ).fetchall()
            for row in stale:
                if row["pid"] is not None and pid_alive(int(row["pid"])):
                    continue
                if row["status"] == "running":
                    conn.execute(
                        "UPDATE pipeline_runs SET status = 'interrupted', phase = NULL, "
                        "error_message = ? WHERE id = ?",
                        (INTERRUPTED_REASON, row["id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE pipeline_runs SET rebuild_status = 'interrupted', phase = NULL, "
                        "error_message = ? WHERE id = ?",
                        (INTERRUPTED_REASON, row["id"]),
                    )
                logger.info("Run %d was interrupted; marked as such", row["id"])
            cur = conn.execute(
                "INSERT INTO pipeline_runs (started_at, status, phase, pid) "
                "VALUES (?, 'running', 'scan', ?)",
                (_now_iso(), pid),
            )
            conn.commit()
        assert cur.lastrowid is not None  # always set after a successful INSERT
        return cur.lastrowid

    def update_progress(
        self,
        run_id: int,
        phase: str,
        files_done: int | None,
        files_total: int | None,
        files_failed: int,
    ) -> None:
        """Record where a running run is (see pipeline/progress.py for the throttling)."""
        self._execute(
            "UPDATE pipeline_runs SET phase = ?, files_done = ?, files_total = ?, "
            "files_failed = ? WHERE id = ? AND status = 'running'",
            (phase, files_done, files_total, files_failed, run_id),
        )

    def finish_run(self, run_id: int, result, rebuild_follows: bool = False) -> None:
        """Record the outcome of the pipeline part of a run.

        With ``rebuild_follows`` (and a ``done`` result) the same UPDATE marks the index
        rebuild as pending, so a reader never sees the run as finished before its documents
        are searchable.
        """
        pending = rebuild_follows and result.status == "done"
        self._execute(
            "UPDATE pipeline_runs SET finished_at = ?, status = ?, files_scanned = ?, "
            "files_new = ?, files_changed = ?, files_resumed = ?, files_skipped = ?, "
            "files_missing = ?, files_failed = ?, files_unclassified = ?, error_message = ?, "
            "phase = ?, rebuild_status = ? WHERE id = ?",
            (
                _now_iso(),
                result.status,
                result.files_scanned,
                result.files_new,
                result.files_changed,
                result.files_resumed,
                result.files_skipped,
                result.files_missing,
                result.files_failed,
                result.files_unclassified,
                _short_error(result.error_message),
                "embed" if pending else None,
                "pending" if pending else None,
                run_id,
            ),
        )

    def set_rebuild(
        self, run_id: int, status: str, error: str | None = None, *, pid: int | None = None
    ) -> None:
        """Record the state of the index rebuild that follows run ``run_id``.

        ``running`` takes over the row's pid (the rebuild process is now the one that has to
        stay alive); ``done``, ``failed`` and ``interrupted`` (the rebuild did not run to its
        end, for example because the agent stopped first) end the run, and ``failed`` and
        ``interrupted`` keep ``error`` as the run's short reason.
        """
        if status == "running":
            self._execute(
                "UPDATE pipeline_runs SET rebuild_status = 'running', phase = 'embed', "
                "files_done = NULL, files_total = NULL, pid = COALESCE(?, pid) WHERE id = ?",
                (pid, run_id),
            )
        elif status in ("done", "failed", "interrupted"):
            self._execute(
                "UPDATE pipeline_runs SET rebuild_status = ?, phase = NULL, finished_at = ?, "
                "error_message = ? WHERE id = ?",
                (status, _now_iso(), None if status == "done" else _short_error(error), run_id),
            )
        else:
            raise ValueError(f"unknown rebuild status: {status!r}")

    def get_run(self, run_id: int) -> dict | None:
        """One pipeline_runs row by id."""
        rows = self._query("SELECT * FROM pipeline_runs WHERE id = ?", (run_id,))
        return dict(rows[0]) if rows else None

    def get_last_run(self) -> dict | None:
        rows = self._query("SELECT * FROM pipeline_runs ORDER BY id DESC LIMIT 1")
        return dict(rows[0]) if rows else None

    def count_failed_files(self) -> int:
        """Files whose last parse failed: what ``--retry-failed`` parses again (issue #402)."""
        rows = self._query("SELECT COUNT(*) AS n FROM files WHERE status = 'error'")
        return int(rows[0]["n"]) if rows else 0

    def count_unclassified_files(self) -> int:
        """Files with text that wait for the classifier (issue #401).

        Active files without a classification version: the classifier could not be reached or
        failed on them (mark_classification_pending), or a run ended between their parse and
        their classification. The next run classifies them; meanwhile they sit in the domain
        they had, or in the fallback domain.
        """
        rows = self._query(
            "SELECT COUNT(*) AS n FROM files WHERE status = 'active' "
            "AND full_text IS NOT NULL AND classification_version IS NULL"
        )
        return int(rows[0]["n"]) if rows else 0

    def count_searchable_files(self) -> list[dict]:
        """Per domain: how many files its shard holds now, and the newest modification time.

        ``embedded_text_hash`` marks a file whose current text is in the shard of its domain: a
        changed, moved, or failed file has none. ``newest`` leaves out a file that was touched
        after its parse (same content, a newer mtime, see touch_file): the shard keeps the time
        it was indexed with, and that is the one a period in a question is compared with. Five
        minutes of slack allow for a file server whose clock runs ahead.
        """
        rows = self._query(
            "SELECT domain, COUNT(*) AS documents, "
            "MAX(CASE WHEN mtime <= strftime('%s', parsed_at) + 300 THEN mtime END) AS newest "
            "FROM files WHERE status = 'active' AND domain IS NOT NULL "
            "AND full_text IS NOT NULL AND embedded_text_hash IS NOT NULL GROUP BY domain"
        )
        return [dict(r) for r in rows]

    def get_stats(self) -> dict:
        by_domain = self._query(
            "SELECT domain, COUNT(*) AS files FROM files "
            "WHERE status = 'active' GROUP BY domain ORDER BY files DESC"
        )
        totals = self._query(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN status = 'missing' THEN 1 ELSE 0 END) AS missing, "
            "SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS errors, "
            "SUM(CASE WHEN status = 'unsupported' THEN 1 ELSE 0 END) AS unsupported "
            "FROM files"
        )
        return {
            "by_domain": [dict(r) for r in by_domain],
            "total": totals[0]["total"] if totals else 0,
            "missing": totals[0]["missing"] or 0 if totals else 0,
            "errors": totals[0]["errors"] or 0 if totals else 0,
            "unsupported": totals[0]["unsupported"] or 0 if totals else 0,
        }
