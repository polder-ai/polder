"""SQLite database for incremental Confluence page tracking.

WAL mode for concurrent reads and writes (server and pipeline).
Supports upserts, version tracking, and re-embed detection through a SHA-256 text hash.
"""

import hashlib
import logging
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from polder_sdk.document_context import DocumentContext

logger = logging.getLogger("confluence.storage.database")

# SQLite's default SQLITE_MAX_VARIABLE_NUMBER is 999 on older builds; keep the
# IN-lists of the batched lookups comfortably below that.
_MAX_QUERY_VARIABLES: int = 500

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS spaces (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    space_key       TEXT NOT NULL UNIQUE,
    name            TEXT,
    last_synced_at  TEXT,
    source          TEXT NOT NULL DEFAULT 'zip',
    -- Above 0: pages were removed and the shard still holds their chunks (#532).
    shard_stale     INTEGER NOT NULL DEFAULT 0,
    -- Fingerprint of the XML export these pages came from; '' while one is being read.
    last_export     TEXT NOT NULL DEFAULT '',
    -- EXTRACTION_VERSION of the last complete REST sync; NULL: never, or before it was kept.
    synced_version  INTEGER
);

CREATE TABLE IF NOT EXISTS pages (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    space_key           TEXT NOT NULL REFERENCES spaces(space_key),
    page_id             TEXT NOT NULL,
    title               TEXT NOT NULL,
    url                 TEXT,
    last_modified       TEXT,
    full_text           TEXT,
    extraction_version  INTEGER,
    embedded_text_hash  TEXT,
    embedding_version   INTEGER,
    source              TEXT NOT NULL DEFAULT 'zip',
    ingested_at         TEXT NOT NULL,
    UNIQUE(space_key, page_id)
);

CREATE TABLE IF NOT EXISTS attachments (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id_fk          INTEGER REFERENCES pages(id),
    space_key           TEXT NOT NULL,
    attachment_id       TEXT NOT NULL,
    file_name           TEXT,
    content_type        TEXT,
    full_text           TEXT,
    extraction_version  INTEGER,
    embedded_text_hash  TEXT,
    embedding_version   INTEGER,
    ingested_at         TEXT NOT NULL,
    UNIQUE(space_key, attachment_id)
);

-- Harvested page images (contract C2). Bytes live content-addressed on disk
-- under media.dir; this table only carries the bookkeeping.
CREATE TABLE IF NOT EXISTS media (
    media_id    TEXT PRIMARY KEY,
    ext         TEXT NOT NULL,
    mime        TEXT NOT NULL,
    byte_size   INTEGER NOT NULL,
    width       INTEGER,
    height      INTEGER,
    ocr_text    TEXT NOT NULL DEFAULT '',
    caption     TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media_refs (
    media_id    TEXT NOT NULL,
    ref_kind    TEXT NOT NULL,   -- 'page' | 'issue' | 'file'
    ref_id      TEXT NOT NULL,   -- page_id | issue_key | abspath
    file_name   TEXT NOT NULL,
    position    INTEGER,
    UNIQUE(media_id, ref_kind, ref_id, file_name)
);

CREATE TABLE IF NOT EXISTS pipeline_runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    status          TEXT NOT NULL DEFAULT 'running',
    source          TEXT NOT NULL,
    pages_ingested  INTEGER DEFAULT 0,
    pages_skipped   INTEGER DEFAULT 0,
    pages_updated   INTEGER DEFAULT 0,
    error_message   TEXT
);

-- Document context: what a page *is*, apart from what it says. Tables of their
-- own instead of columns on pages, because the values are multi-valued and
-- because prune_pages() can then take them along with a single DELETE.
CREATE TABLE IF NOT EXISTS page_labels (
    page_id_fk          INTEGER NOT NULL REFERENCES pages(id),
    label               TEXT NOT NULL,
    position            INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (page_id_fk, label)
);

CREATE TABLE IF NOT EXISTS page_ancestors (
    page_id_fk          INTEGER NOT NULL REFERENCES pages(id),
    ancestor_title      TEXT NOT NULL,
    depth               INTEGER NOT NULL,
    PRIMARY KEY (page_id_fk, depth)
);

CREATE INDEX IF NOT EXISTS idx_pages_space_key ON pages(space_key);
CREATE INDEX IF NOT EXISTS idx_pages_last_modified ON pages(space_key, last_modified);
CREATE INDEX IF NOT EXISTS idx_pages_embed_version ON pages(embedding_version, space_key);
CREATE INDEX IF NOT EXISTS idx_attachments_page ON attachments(page_id_fk);
CREATE INDEX IF NOT EXISTS idx_media_refs_ref ON media_refs(ref_kind, ref_id);
"""


# O5: only text-bearing document attachments become index documents of their
# own. Image OCR is already inlined into the owning page through the C1
# markers, so embedding those separately would duplicate the same sentences.
_DOC_ATTACHMENT_PREDICATE = """
    (
        LOWER(a.file_name) LIKE '%.pdf'
        OR LOWER(a.file_name) LIKE '%.docx'
        OR LOWER(a.content_type) LIKE '%pdf%'
        OR LOWER(a.content_type) LIKE '%wordprocessingml%'
        OR LOWER(a.content_type) LIKE '%msword%'
    )
"""


def compute_text_hash(text: str | None) -> str:
    """SHA-256 hash of full_text, used to detect pages that need re-embedding."""
    if not text:
        return ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _synced_after(page: sqlite3.Row, as_of: datetime | None) -> bool:
    """Whether the REST sync stored this page after ``as_of``."""
    if as_of is None or page["source"] != "api":
        return False
    return datetime.fromisoformat(page["ingested_at"]) > as_of


class Database:
    """SQLite database wrapper for the Confluence RAG agent."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = None
        self._read_only = False

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            if self._read_only:
                # A read-only connection must not touch the file at all, so
                # neither the WAL nor the foreign-keys pragma is applied:
                # switching journal_mode rewrites the database header.
                self._conn = sqlite3.connect(self._read_only_uri(), uri=True)
                self._conn.row_factory = sqlite3.Row
                return self._conn
            self._conn = sqlite3.connect(str(self.db_path))
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
        return self._conn

    def _read_only_uri(self) -> str:
        """Build the ``file:…?mode=ro`` URI used for read-only opens."""
        path = self.db_path if self.db_path.is_absolute() else self.db_path.resolve()
        return f"{path.as_uri()}?mode=ro"

    def initialize(self, read_only: bool = False) -> None:
        """Create the schema, or open an existing database read-only.

        Args:
            read_only: open through a ``file:…?mode=ro`` URI and skip both the
                schema script and the migrations. Used by ``--dry-run`` so that
                merely inspecting the agent never rewrites the (possibly large)
                database file. Raises ``sqlite3.OperationalError`` when the
                file does not exist: read-only mode never creates one.
        """
        self._read_only = read_only
        if read_only:
            self._get_conn()
            logger.info("Database opened read-only: %s", self.db_path)
            return

        conn = self._get_conn()
        conn.executescript(SCHEMA)
        # Columns from after the first release, for a database from before them.
        self._add_space_column(conn, "shard_stale", "INTEGER NOT NULL DEFAULT 0")
        self._add_space_column(conn, "last_export", "TEXT NOT NULL DEFAULT ''")
        self._add_space_column(conn, "synced_version", "INTEGER")
        conn.commit()
        logger.info("Database initialized: %s", self.db_path)

    @staticmethod
    def _add_space_column(conn: sqlite3.Connection, name: str, definition: str) -> None:
        """Add a column to ``spaces`` in a database from before the column existed (#532)."""

        def exists() -> bool:
            return any(row["name"] == name for row in conn.execute("PRAGMA table_info(spaces)"))

        if exists():
            return
        try:
            conn.execute(f"ALTER TABLE spaces ADD COLUMN {name} {definition}")
        except sqlite3.OperationalError:
            if not exists():  # else another process added it in between
                raise

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    # --- Space management ---

    def upsert_space(self, space_key: str, name: str = "", source: str = "zip") -> None:
        """Register a space if not already known.

        An empty ``name`` leaves the stored one alone. Not every caller knows
        the display name — the ZIP path only learns it when the export manifest
        carries one — and overwriting a known name with "" would lose it on the
        next run that happens to go through a nameless path.
        """
        conn = self._get_conn()
        conn.execute(
            """
            INSERT INTO spaces (space_key, name, source)
            VALUES (?, ?, ?)
            ON CONFLICT(space_key) DO UPDATE SET
                name = CASE
                    WHEN excluded.name != '' THEN excluded.name
                    ELSE spaces.name
                END
            """,
            (space_key, name, source),
        )
        conn.commit()

    def update_space_synced_at(
        self, space_key: str, synced_at: str, extraction_version: int | None = None
    ) -> None:
        """Record that everything modified before ``synced_at`` (ISO 8601) is in the database.

        The next sync asks for pages modified since then, so pass the time the sync *started*: a
        page edited while it ran would otherwise be skipped until its next edit.
        ``extraction_version`` is the version all those pages were extracted with.
        """
        conn = self._get_conn()
        conn.execute(
            "UPDATE spaces SET last_synced_at = ?, synced_version = ? WHERE space_key = ?",
            (synced_at, extraction_version, space_key),
        )
        conn.commit()

    def get_space_synced_version(self, space_key: str) -> int | None:
        """The ``extraction_version`` of the last complete REST sync, or None."""
        conn = self._get_conn()
        row = conn.execute(
            "SELECT synced_version FROM spaces WHERE space_key = ?", (space_key,)
        ).fetchone()
        return row["synced_version"] if row else None

    def set_space_export(self, space_key: str, fingerprint: str) -> None:
        """Record which XML export the pages of a space came from; "" for none, or not all yet."""
        conn = self._get_conn()
        conn.execute(
            "UPDATE spaces SET last_export = ? WHERE space_key = ?", (fingerprint, space_key)
        )
        conn.commit()

    def get_space_export(self, space_key: str) -> str:
        """The fingerprint :meth:`set_space_export` stored, or ""."""
        conn = self._get_conn()
        row = conn.execute(
            "SELECT last_export FROM spaces WHERE space_key = ?", (space_key,)
        ).fetchone()
        return row["last_export"] if row else ""

    def get_space_last_synced(self, space_key: str) -> str | None:
        """Return last_synced_at for a space, or None if never synced."""
        conn = self._get_conn()
        row = conn.execute(
            "SELECT last_synced_at FROM spaces WHERE space_key = ?",
            (space_key,),
        ).fetchone()
        return row["last_synced_at"] if row else None

    def get_all_known_spaces(self) -> list[str]:
        """Return all space keys that have at least one page."""
        conn = self._get_conn()
        rows = conn.execute("SELECT DISTINCT space_key FROM pages ORDER BY space_key").fetchall()
        return [r["space_key"] for r in rows]

    def get_shard_stale(self, space_key: str) -> int:
        """Above 0 when the shard still holds chunks of removed pages.

        Read it before the pages a rebuild uses, and hand it to :meth:`clear_shard_stale`.
        """
        conn = self._get_conn()
        row = conn.execute(
            "SELECT shard_stale FROM spaces WHERE space_key = ?", (space_key,)
        ).fetchone()
        return int(row["shard_stale"]) if row else 0

    def clear_shard_stale(self, space_key: str, seen: int) -> None:
        """Record that the saved shard no longer holds the pages removed up to ``seen``.

        Pages that were removed after ``seen`` was read may be in that shard: the count has
        changed then, and the space stays stale.
        """
        conn = self._get_conn()
        conn.execute(
            "UPDATE spaces SET shard_stale = 0 WHERE space_key = ? AND shard_stale = ?",
            (space_key, seen),
        )
        conn.commit()

    def count_pages(self) -> int:
        """Total number of pages already in the database.

        Used to tell an empty first run apart from an environment error: a
        fetcher that finds no source files while the database already holds
        pages means the exports were never pulled onto this machine.
        """
        conn = self._get_conn()
        row = conn.execute("SELECT COUNT(*) AS n FROM pages").fetchone()
        return int(row["n"]) if row else 0

    # --- Page management ---

    def replace_page_context(
        self,
        page_db_id: int,
        labels: Iterable[str] = (),
        ancestors: Iterable[str] = (),
    ) -> None:
        """Set a page's labels and ancestor chain, replacing what was there.

        Replace, never merge: a label removed in Confluence has to disappear
        here as well, and the export is the whole truth about a page.

        ``ancestors`` runs from root to direct parent — the order a breadcrumb
        reads in — and that order is preserved in ``depth``.

        Both are in the chunks of the page, so a change marks the page for re-embedding.
        """
        conn = self._get_conn()
        before = self._page_context(page_db_id)
        conn.execute("DELETE FROM page_labels WHERE page_id_fk = ?", (page_db_id,))
        conn.execute("DELETE FROM page_ancestors WHERE page_id_fk = ?", (page_db_id,))

        seen: set[str] = set()
        position = 0
        for label in labels:
            text = str(label or "").strip()
            key = text.casefold()
            if not text or key in seen:
                continue
            seen.add(key)
            conn.execute(
                "INSERT INTO page_labels (page_id_fk, label, position) VALUES (?,?,?)",
                (page_db_id, text, position),
            )
            position += 1

        for depth, title in enumerate(ancestors):
            text = str(title or "").strip()
            if not text:
                continue
            conn.execute(
                "INSERT INTO page_ancestors (page_id_fk, ancestor_title, depth) VALUES (?,?,?)",
                (page_db_id, text, depth),
            )
        if self._page_context(page_db_id) != before:
            conn.execute("UPDATE pages SET embedded_text_hash = NULL WHERE id = ?", (page_db_id,))
        conn.commit()

    def get_context_for_page(self, space_key: str, page_id: str) -> "DocumentContext":
        """Return the DocumentContext (labels and ancestors) of one page."""
        conn = self._get_conn()
        row = conn.execute(
            "SELECT id FROM pages WHERE space_key = ? AND page_id = ?",
            (space_key, page_id),
        ).fetchone()
        return DocumentContext() if row is None else self._page_context(row["id"])

    def _page_context(self, db_id: int) -> "DocumentContext":
        conn = self._get_conn()
        labels = [
            r["label"]
            for r in conn.execute(
                "SELECT label FROM page_labels WHERE page_id_fk = ? ORDER BY position, label",
                (db_id,),
            )
        ]
        ancestors = [
            r["ancestor_title"]
            for r in conn.execute(
                "SELECT ancestor_title FROM page_ancestors WHERE page_id_fk = ? ORDER BY depth",
                (db_id,),
            )
        ]
        return DocumentContext(labels=tuple(labels), ancestors=tuple(ancestors))

    def prune_pages(
        self, space_key: str, keep_page_ids: Iterable[str], as_of: datetime | None = None
    ) -> int:
        """Drop pages of one space that the current export no longer holds.

        The ingest is an upsert, so a page that disappears from the export
        would otherwise linger forever. That became visible when the parser
        started skipping historical revisions: without this the revision rows
        of a space simply stayed behind and the filter changed nothing.

        Deletes the page rows plus everything anchored to them —
        ``attachments`` (by foreign key) and ``media_refs`` (by page id). The
        content-addressed ``media`` rows are left alone on purpose: the same
        bytes may still be referenced from another page, so orphans are left
        for a separate media cleanup.

        The same transaction marks the space's shard stale: its index has no point delete, so
        the chunks of these pages stay findable until the shard is rebuilt.

        ``as_of`` is the time of the export: a page the REST sync stored after it stays.

        Returns the number of pages deleted. An empty ``keep_page_ids`` is
        refused: no caller has a legitimate reason to empty a whole space, and
        a parser that suddenly recognizes nothing must not wipe the corpus.
        """
        keep = [p for p in dict.fromkeys(keep_page_ids) if p]
        if not keep:
            logger.warning(
                "prune_pages(%s) received an empty keep list: skipped, because "
                "it would delete the whole space.",
                space_key,
            )
            return 0

        conn = self._get_conn()
        placeholders = ",".join("?" * len(keep))
        params = [space_key, *keep]
        stale = [
            (row["id"], row["page_id"])
            for row in conn.execute(
                f"SELECT id, page_id, source, ingested_at FROM pages WHERE space_key = ? "
                f"AND page_id NOT IN ({placeholders})",
                params,
            ).fetchall()
            if not _synced_after(row, as_of)
        ]
        if not stale:
            return 0
        self._delete_pages(space_key, stale)
        logger.info("[%s] %d stale pages pruned", space_key, len(stale))
        return len(stale)

    def delete_page(self, space_key: str, page_id: str) -> bool:
        """Remove one page that no longer exists in Confluence; False when it was not stored."""
        conn = self._get_conn()
        row = conn.execute(
            "SELECT id FROM pages WHERE space_key = ? AND page_id = ?", (space_key, page_id)
        ).fetchone()
        if row is None:
            return False
        self._delete_pages(space_key, [(row["id"], page_id)])
        return True

    def _delete_pages(self, space_key: str, stale: list[tuple[int, str]]) -> None:
        """Delete pages, as (database id, page id), with all that hangs on them."""
        conn = self._get_conn()
        db_ids = [s[0] for s in stale]
        page_ids = [s[1] for s in stale]
        with conn:  # all or nothing, also when a statement fails halfway
            # A count, not a flag, see clear_shard_stale().
            conn.execute(
                "UPDATE spaces SET shard_stale = shard_stale + 1 WHERE space_key = ?",
                (space_key,),
            )
            for chunk_start in range(0, len(stale), 500):
                ids = db_ids[chunk_start : chunk_start + 500]
                pids = page_ids[chunk_start : chunk_start + 500]
                marks = ",".join("?" * len(ids))
                conn.execute(f"DELETE FROM page_labels WHERE page_id_fk IN ({marks})", ids)
                conn.execute(f"DELETE FROM page_ancestors WHERE page_id_fk IN ({marks})", ids)
                conn.execute(f"DELETE FROM attachments WHERE page_id_fk IN ({marks})", ids)
                conn.execute(
                    f"DELETE FROM media_refs WHERE ref_kind = 'page' "
                    f"AND ref_id IN ({','.join('?' * len(pids))})",
                    pids,
                )
                conn.execute(f"DELETE FROM pages WHERE id IN ({marks})", ids)

    def prune_attachments(self, space_key: str, keep_attachment_ids: Iterable[str]) -> int:
        """Drop the attachments of a space that the current export no longer holds.

        Marks the shard stale when one of them is in it, see :meth:`prune_pages`. Returns the
        number of attachments deleted. An empty list is a space without attachments.
        """
        keep = set(keep_attachment_ids)
        conn = self._get_conn()
        stale = [
            row
            for row in conn.execute(
                "SELECT id, attachment_id, embedding_version FROM attachments WHERE space_key = ?",
                (space_key,),
            ).fetchall()
            if row["attachment_id"] not in keep
        ]
        if not stale:
            return 0
        with conn:
            if any(row["embedding_version"] is not None for row in stale):
                conn.execute(
                    "UPDATE spaces SET shard_stale = shard_stale + 1 WHERE space_key = ?",
                    (space_key,),
                )
            conn.executemany("DELETE FROM attachments WHERE id = ?", [(r["id"],) for r in stale])
        logger.info("[%s] %d stale attachments pruned", space_key, len(stale))
        return len(stale)

    def prune_page_images(
        self, page_db_id: int, page_id: str, keep: Iterable[tuple[str, str]], unread: Iterable[str]
    ) -> int:
        """Drop the image references of a page that the current export no longer holds.

        Without this an image that was replaced under the same name keeps a reference to its old
        bytes, and the answer may show those. ``keep`` holds (media id, file name) pairs, and
        ``unread`` the names of files that the export lists without their content: these keep what
        they had. A change marks the page for re-embedding, because its chunks name their images.
        """
        kept, kept_names = set(keep), set(unread)
        conn = self._get_conn()
        stale = [
            (row["rowid"],)
            for row in conn.execute(
                "SELECT rowid, media_id, file_name FROM media_refs "
                "WHERE ref_kind = 'page' AND ref_id = ?",
                (page_id,),
            ).fetchall()
            if (row["media_id"], row["file_name"]) not in kept
            and row["file_name"] not in kept_names
        ]
        if stale:
            with conn:
                conn.executemany("DELETE FROM media_refs WHERE rowid = ?", stale)
                conn.execute(
                    "UPDATE pages SET embedded_text_hash = NULL WHERE id = ?", (page_db_id,)
                )
        return len(stale)

    def get_page_extraction_version(self, space_key: str, page_id: str) -> int | None:
        """The version a stored page was extracted with; None when it is not stored."""
        conn = self._get_conn()
        row = conn.execute(
            "SELECT extraction_version FROM pages WHERE space_key = ? AND page_id = ?",
            (space_key, page_id),
        ).fetchone()
        return row["extraction_version"] if row else None

    def upsert_page(
        self,
        space_key: str,
        page_id: str,
        title: str,
        full_text: str,
        extraction_version: int,
        url: str = "",
        last_modified: str = "",
        source: str = "zip",
        as_of: datetime | None = None,
    ) -> tuple[int, bool]:
        """Upsert a page. Returns (db_id, text_changed).

        text_changed=True means embedded_text_hash was set to NULL (the page
        needs re-embedding). That happens when the text or the title, which is
        in every chunk, changed since the last embedding.

        ``as_of`` is the time of the export the page comes from: a page the REST
        sync stored after it is newer and stays as it is.
        """
        conn = self._get_conn()
        new_hash = compute_text_hash(full_text)
        now = _now_iso()

        existing = conn.execute(
            "SELECT id, title, embedded_text_hash, source, ingested_at FROM pages "
            "WHERE space_key = ? AND page_id = ?",
            (space_key, page_id),
        ).fetchone()

        if existing and _synced_after(existing, as_of):
            return existing["id"], False
        if existing:
            db_id = existing["id"]
            old_hash = existing["embedded_text_hash"]
            text_changed = not old_hash or old_hash != new_hash or existing["title"] != title

            # Set embedded_text_hash to NULL when text changes → triggers re-embed
            new_embed_hash = None if text_changed else old_hash

            conn.execute(
                """
                UPDATE pages SET
                    title = ?, url = ?, last_modified = ?, full_text = ?,
                    extraction_version = ?, embedded_text_hash = ?,
                    source = ?, ingested_at = ?
                WHERE id = ?
                """,
                (
                    title,
                    url,
                    last_modified,
                    full_text,
                    extraction_version,
                    new_embed_hash,
                    source,
                    now,
                    db_id,
                ),
            )
        else:
            text_changed = True
            cursor = conn.execute(
                """
                INSERT INTO pages
                    (space_key, page_id, title, url, last_modified, full_text,
                     extraction_version, source, ingested_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    space_key,
                    page_id,
                    title,
                    url,
                    last_modified,
                    full_text,
                    extraction_version,
                    source,
                    now,
                ),
            )
            db_id = cursor.lastrowid

        conn.commit()
        return db_id, text_changed

    def upsert_attachment(
        self,
        space_key: str,
        attachment_id: str,
        full_text: str,
        extraction_version: int,
        file_name: str = "",
        content_type: str = "",
        page_id_fk: int | None = None,
    ) -> int:
        """Upsert an attachment. Returns the db id."""
        conn = self._get_conn()
        new_hash = compute_text_hash(full_text)
        now = _now_iso()

        existing = conn.execute(
            "SELECT id, file_name, embedded_text_hash FROM attachments "
            "WHERE space_key = ? AND attachment_id = ?",
            (space_key, attachment_id),
        ).fetchone()

        if existing:
            db_id = existing["id"]
            old_hash = existing["embedded_text_hash"]
            # The file name is the title in every chunk.
            unchanged = old_hash == new_hash and existing["file_name"] == file_name
            new_embed_hash = old_hash if unchanged else None

            conn.execute(
                """
                UPDATE attachments SET
                    file_name = ?, content_type = ?, full_text = ?,
                    extraction_version = ?, embedded_text_hash = ?,
                    page_id_fk = ?, ingested_at = ?
                WHERE id = ?
                """,
                (
                    file_name,
                    content_type,
                    full_text,
                    extraction_version,
                    new_embed_hash,
                    page_id_fk,
                    now,
                    db_id,
                ),
            )
        else:
            cursor = conn.execute(
                """
                INSERT INTO attachments
                    (space_key, attachment_id, file_name, content_type, full_text,
                     extraction_version, page_id_fk, ingested_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    space_key,
                    attachment_id,
                    file_name,
                    content_type,
                    full_text,
                    extraction_version,
                    page_id_fk,
                    now,
                ),
            )
            db_id = cursor.lastrowid

        conn.commit()
        return db_id

    # --- Media management (contract C2) ---

    def upsert_media(
        self,
        media_id: str,
        ext: str,
        mime: str,
        byte_size: int,
        width: int | None = None,
        height: int | None = None,
        ocr_text: str = "",
        caption: str = "",
    ) -> None:
        """Register harvested image bytes. Idempotent on media_id (sha256).

        A repeat harvest of the same bytes refreshes the metadata but never
        wipes an existing OCR text or caption with an empty value — the same
        image can be attached to several pages and only one of those passes
        may have produced OCR output.
        """
        conn = self._get_conn()
        conn.execute(
            """
            INSERT INTO media
                (media_id, ext, mime, byte_size, width, height,
                 ocr_text, caption, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(media_id) DO UPDATE SET
                ext = excluded.ext,
                mime = excluded.mime,
                byte_size = excluded.byte_size,
                width = COALESCE(excluded.width, media.width),
                height = COALESCE(excluded.height, media.height),
                ocr_text = CASE
                    WHEN excluded.ocr_text != '' THEN excluded.ocr_text
                    ELSE media.ocr_text END,
                caption = CASE
                    WHEN excluded.caption != '' THEN excluded.caption
                    ELSE media.caption END
            """,
            (
                media_id,
                ext,
                mime,
                byte_size,
                width,
                height,
                ocr_text or "",
                caption or "",
                _now_iso(),
            ),
        )
        conn.commit()

    def upsert_media_ref(
        self,
        media_id: str,
        ref_kind: str,
        ref_id: str,
        file_name: str,
        position: int | None = None,
    ) -> None:
        """Link a media_id to the page/issue/file it appears on."""
        conn = self._get_conn()
        conn.execute(
            """
            INSERT INTO media_refs (media_id, ref_kind, ref_id, file_name, position)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(media_id, ref_kind, ref_id, file_name) DO UPDATE SET
                position = excluded.position
            """,
            (media_id, ref_kind, ref_id, file_name, position),
        )
        conn.commit()

    def get_media_for_page(self, space_key: str, page_id: str) -> list[dict]:
        """Return the images harvested for one page, ordered by position.

        The space key is used to scope the lookup: media_refs itself is
        space-agnostic (ref_id is the bare Confluence page id), so the page
        must exist in the requested space for anything to be returned.
        """
        conn = self._get_conn()
        rows = conn.execute(
            """
            SELECT r.file_name, r.position,
                   m.media_id, m.ext, m.mime, m.byte_size,
                   m.width, m.height, m.ocr_text, m.caption,
                   (
                     SELECT a.attachment_id FROM attachments a
                     WHERE a.page_id_fk = p.id
                       AND lower(a.file_name) = lower(r.file_name)
                     ORDER BY a.id LIMIT 1
                   ) AS attachment_id
            FROM media_refs r
            JOIN media m ON m.media_id = r.media_id
            JOIN pages p ON p.space_key = ? AND p.page_id = r.ref_id
            WHERE r.ref_kind = 'page'
              AND r.ref_id = ?
            ORDER BY r.position IS NULL, r.position, r.file_name
            """,
            (space_key, page_id),
        ).fetchall()
        return [dict(r) for r in rows]

    def count_media_refs(self, media_ids: Iterable[str]) -> dict[str, int]:
        """Count how many distinct sources reference each of these images.

        Corpus dedupe (C2): an image that shows up on dozens of pages is house
        style (logo, letterhead), not content. The whole set is counted in one
        query per batch — a query per image would add N round-trips to every
        answer. Ids without a single ``media_refs`` row come back as 0, so
        callers never need a ``.get(id, 0)`` dance.
        """
        wanted = [m for m in dict.fromkeys(media_ids) if m]
        counts: dict[str, int] = {m: 0 for m in wanted}
        if not wanted:
            return counts

        conn = self._get_conn()
        for start in range(0, len(wanted), _MAX_QUERY_VARIABLES):
            batch = wanted[start : start + _MAX_QUERY_VARIABLES]
            placeholders = ",".join("?" * len(batch))
            rows = conn.execute(
                f"""
                SELECT media_id, COUNT(DISTINCT ref_kind || '|' || ref_id) AS n
                FROM media_refs
                WHERE media_id IN ({placeholders})
                GROUP BY media_id
                """,
                batch,
            ).fetchall()
            for row in rows:
                counts[row["media_id"]] = int(row["n"])
        return counts

    def has_media(self) -> bool:
        """Whether any harvested image is registered."""
        conn = self._get_conn()
        return conn.execute("SELECT 1 FROM media LIMIT 1").fetchone() is not None

    def get_media_mime(self, media_id: str) -> str | None:
        """Return the stored content type for a media id, or None if unknown."""
        conn = self._get_conn()
        row = conn.execute("SELECT mime FROM media WHERE media_id = ?", (media_id,)).fetchone()
        return row["mime"] if row else None

    # --- Embedding management ---

    def mark_embedded(self, page_db_id: int, embedding_version: int, text_hash: str | None) -> None:
        """Stamp a page after successful embedding.

        ``text_hash`` None, before the shard is saved, says that it *may* hold this page: a run
        that dies there leaves a page that the next run cannot take for new.
        """
        conn = self._get_conn()
        conn.execute(
            """
            UPDATE pages SET embedding_version = ?, embedded_text_hash = ?
            WHERE id = ?
            """,
            (embedding_version, text_hash, page_db_id),
        )
        conn.commit()

    def get_pages_to_embed_for_space(
        self, space_key: str, target_embedding_version: int
    ) -> list[dict]:
        """Return pages that need (re-)embedding.

        Includes pages where:
        - embedding_version IS NULL (never embedded)
        - embedding_version < target (version bump)
        - embedded_text_hash IS NULL (text changed since last embed)
        """
        conn = self._get_conn()
        rows = conn.execute(
            """
            SELECT id, space_key, page_id, title, full_text,
                   embedding_version, embedded_text_hash
            FROM pages
            WHERE space_key = ?
              AND full_text IS NOT NULL
              AND (
                embedding_version IS NULL
                OR embedding_version < ?
                OR embedded_text_hash IS NULL
              )
            ORDER BY id
            """,
            (space_key, target_embedding_version),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_pages_with_text_for_space(self, space_key: str) -> list[dict]:
        """Return all pages with full_text for a space (for full shard rebuild)."""
        conn = self._get_conn()
        rows = conn.execute(
            """
            SELECT id, space_key, page_id, title, full_text,
                   embedded_text_hash, embedding_version
            FROM pages
            WHERE space_key = ? AND full_text IS NOT NULL
            ORDER BY id
            """,
            (space_key,),
        ).fetchall()
        return [dict(r) for r in rows]

    def mark_attachment_embedded(
        self, attachment_db_id: int, embedding_version: int, text_hash: str | None
    ) -> None:
        """Stamp an attachment after successful embedding; see :meth:`mark_embedded`."""
        conn = self._get_conn()
        conn.execute(
            """
            UPDATE attachments SET embedding_version = ?, embedded_text_hash = ?
            WHERE id = ?
            """,
            (embedding_version, text_hash, attachment_db_id),
        )
        conn.commit()

    def get_attachments_to_embed_for_space(
        self, space_key: str, target_embedding_version: int
    ) -> list[dict]:
        """Return document attachments that need (re-)embedding (O5).

        Same dirty rules as get_pages_to_embed_for_space.
        """
        conn = self._get_conn()
        rows = conn.execute(
            f"""
            SELECT a.id, a.space_key, a.attachment_id, a.file_name, a.content_type,
                   a.full_text, a.embedding_version, a.embedded_text_hash,
                   p.page_id AS page_id
            FROM attachments a
            LEFT JOIN pages p ON p.id = a.page_id_fk
            WHERE a.space_key = ?
              AND a.full_text IS NOT NULL
              AND TRIM(a.full_text) != ''
              AND {_DOC_ATTACHMENT_PREDICATE}
              AND (
                a.embedding_version IS NULL
                OR a.embedding_version < ?
                OR a.embedded_text_hash IS NULL
              )
            ORDER BY a.id
            """,
            (space_key, target_embedding_version),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_attachments_with_text_for_space(self, space_key: str) -> list[dict]:
        """Return all embeddable document attachments for a space (full rebuild)."""
        conn = self._get_conn()
        rows = conn.execute(
            f"""
            SELECT a.id, a.space_key, a.attachment_id, a.file_name, a.content_type,
                   a.full_text, a.embedding_version, a.embedded_text_hash,
                   p.page_id AS page_id
            FROM attachments a
            LEFT JOIN pages p ON p.id = a.page_id_fk
            WHERE a.space_key = ?
              AND a.full_text IS NOT NULL
              AND TRIM(a.full_text) != ''
              AND {_DOC_ATTACHMENT_PREDICATE}
            ORDER BY a.id
            """,
            (space_key,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_spaces_needing_embedding(self, target_embedding_version: int) -> list[str]:
        """Return space keys with at least one page or attachment to (re-)embed, or to remove.

        Attachments joined the index in EXTRACTION_VERSION 2 (O5), so a space
        whose pages are all clean can still be dirty because of an attachment. A space whose
        shard holds removed pages (``shard_stale``) is dirty too, also without a page left.
        """
        conn = self._get_conn()
        rows = conn.execute(
            f"""
            SELECT DISTINCT space_key FROM (
                SELECT space_key FROM pages
                WHERE full_text IS NOT NULL
                  AND (
                    embedding_version IS NULL
                    OR embedding_version < ?
                    OR embedded_text_hash IS NULL
                  )
                UNION
                SELECT a.space_key FROM attachments a
                WHERE a.full_text IS NOT NULL
                  AND TRIM(a.full_text) != ''
                  AND {_DOC_ATTACHMENT_PREDICATE}
                  AND (
                    a.embedding_version IS NULL
                    OR a.embedding_version < ?
                    OR a.embedded_text_hash IS NULL
                  )
                UNION
                SELECT space_key FROM spaces WHERE shard_stale > 0
            )
            ORDER BY space_key
            """,
            (target_embedding_version, target_embedding_version),
        ).fetchall()
        return [r["space_key"] for r in rows]

    def count_searchable_pages(self) -> list[dict]:
        """Per space: its key, its name, and how many of its pages are in the shard now.

        ``embedded_text_hash`` marks a page whose current text is in the shard: a new or changed
        page has none, and one without text an empty one. Attachments are not counted.
        """
        conn = self._get_conn()
        rows = conn.execute(
            """
            SELECT s.space_key, s.name, COUNT(*) AS documents
            FROM pages p JOIN spaces s ON s.space_key = p.space_key
            WHERE p.full_text IS NOT NULL AND p.embedded_text_hash != ''
            GROUP BY s.space_key, s.name
            """
        ).fetchall()
        return [dict(r) for r in rows]

    # --- Pipeline run tracking ---

    def start_pipeline_run(self, source: str) -> int:
        """Insert a pipeline_run row and return its id."""
        conn = self._get_conn()
        cursor = conn.execute(
            "INSERT INTO pipeline_runs (started_at, status, source) VALUES (?, 'running', ?)",
            (_now_iso(), source),
        )
        conn.commit()
        return int(cursor.lastrowid or 0)  # always set after an INSERT

    def finish_pipeline_run(
        self,
        run_id: int,
        pages_ingested: int = 0,
        pages_skipped: int = 0,
        pages_updated: int = 0,
        error_message: str | None = None,
    ) -> None:
        """Update pipeline_run with final counts and status."""
        status = "failed" if error_message else "done"
        conn = self._get_conn()
        conn.execute(
            """
            UPDATE pipeline_runs SET
                finished_at = ?, status = ?,
                pages_ingested = ?, pages_skipped = ?, pages_updated = ?,
                error_message = ?
            WHERE id = ?
            """,
            (
                _now_iso(),
                status,
                pages_ingested,
                pages_skipped,
                pages_updated,
                error_message,
                run_id,
            ),
        )
        conn.commit()
