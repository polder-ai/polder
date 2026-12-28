"""SQLite database for incremental Jira issue tracking.

WAL mode for concurrent read/write access (server + pipeline).
Supports: upsert, version tracking, re-embed detection via SHA256 hash.

The schema mirrors the Confluence agent layout, adapted to the Jira domain:
projects (≈ spaces), issues (≈ pages), comments, attachments, links,
transitions (status changelog), pipeline_runs.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger("jira.storage.database")

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS projects (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    project_key     TEXT NOT NULL UNIQUE,
    name            TEXT,
    lead            TEXT,
    last_synced_at  TEXT,
    source          TEXT NOT NULL DEFAULT 'zip'
);

CREATE TABLE IF NOT EXISTS issues (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    project_key         TEXT NOT NULL REFERENCES projects(project_key),
    issue_key           TEXT NOT NULL UNIQUE,
    issue_type          TEXT,
    status              TEXT,
    priority            TEXT,
    summary             TEXT,
    description         TEXT,
    full_text           TEXT,
    reporter            TEXT,
    assignee            TEXT,
    resolution          TEXT,
    created             TEXT,
    updated             TEXT,
    extraction_version  INTEGER,
    embedded_text_hash  TEXT,
    embedding_version   INTEGER,
    source              TEXT NOT NULL DEFAULT 'zip',
    ingested_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS comments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_key       TEXT NOT NULL REFERENCES issues(issue_key) ON DELETE CASCADE,
    comment_id      TEXT NOT NULL,
    author          TEXT,
    created         TEXT,
    body            TEXT,
    UNIQUE(issue_key, comment_id)
);

CREATE TABLE IF NOT EXISTS attachments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_key       TEXT NOT NULL REFERENCES issues(issue_key) ON DELETE CASCADE,
    attachment_id   TEXT NOT NULL,
    file_name       TEXT,
    mime            TEXT,
    extracted_text  TEXT,
    ingested_at     TEXT NOT NULL,
    UNIQUE(issue_key, attachment_id)
);

CREATE TABLE IF NOT EXISTS links (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    from_issue      TEXT NOT NULL,
    to_issue        TEXT NOT NULL,
    link_type       TEXT NOT NULL,
    UNIQUE(from_issue, to_issue, link_type)
);

CREATE TABLE IF NOT EXISTS transitions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_key       TEXT NOT NULL REFERENCES issues(issue_key) ON DELETE CASCADE,
    from_status     TEXT,
    to_status       TEXT,
    at              TEXT,
    by              TEXT
);

-- Harvested images. The bytes live content-addressed on disk
-- under media.dir; these tables only hold the bookkeeping. No foreign key on
-- media_refs.ref_id: media are harvested before the issue rows are written.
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
    ref_kind    TEXT NOT NULL,      -- 'issue' for this agent
    ref_id      TEXT NOT NULL,      -- issue_key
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
    issues_ingested INTEGER DEFAULT 0,
    issues_skipped  INTEGER DEFAULT 0,
    issues_updated  INTEGER DEFAULT 0,
    error_message   TEXT
);

CREATE INDEX IF NOT EXISTS idx_issues_project       ON issues(project_key);
CREATE INDEX IF NOT EXISTS idx_issues_updated       ON issues(project_key, updated);
CREATE INDEX IF NOT EXISTS idx_issues_embed_version ON issues(embedding_version, project_key);
CREATE INDEX IF NOT EXISTS idx_comments_issue       ON comments(issue_key);
CREATE INDEX IF NOT EXISTS idx_attachments_issue    ON attachments(issue_key);
CREATE INDEX IF NOT EXISTS idx_links_from           ON links(from_issue);
CREATE INDEX IF NOT EXISTS idx_links_to             ON links(to_issue);
CREATE INDEX IF NOT EXISTS idx_transitions_issue    ON transitions(issue_key);
CREATE INDEX IF NOT EXISTS idx_media_refs_ref        ON media_refs(ref_kind, ref_id);
"""


def compute_text_hash(text: str | None) -> str:
    """SHA256 hash of the composed full_text, used for re-embed detection."""
    if not text:
        return ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


# SQLite's compiled-in host-parameter ceiling is 32766 on modern builds and 999
# on older ones; stay well below the lower bound when expanding an IN (...) list.
_MAX_SQL_VARIABLES = 900


class Database:
    """SQLite database wrapper for the Jira agent."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = None
        self._read_only = False

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            if self._read_only and str(self.db_path) != ":memory:":
                # `mode=ro` refuses every write at the connection level, so a
                # dry run can never touch the database file. The URI form needs
                # an absolute path; as_uri() percent-encodes spaces and other
                # URI-significant characters for us.
                self._conn = sqlite3.connect(
                    f"{self.db_path.resolve().as_uri()}?mode=ro",
                    uri=True,
                )
            else:
                self._conn = sqlite3.connect(str(self.db_path))
            self._conn.row_factory = sqlite3.Row
            # `PRAGMA journal_mode=WAL` rewrites the file header, so it is a
            # write and must be skipped on a read-only connection.
            if str(self.db_path) != ":memory:" and not self._read_only:
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
        return self._conn

    def initialize(self, read_only: bool = False) -> None:
        """Create schema if not exists, or open the file for inspection only.

        Args:
            read_only: open through a `file:...?mode=ro` URI and skip the
                schema DDL and every migration, so nothing is written. Used by
                `polder-jira-pipeline --dry-run`, which must leave the database
                byte-identical.

        Raises:
            FileNotFoundError: read_only was requested for a database that does
                not exist yet — SQLite cannot create it in read-only mode.
        """
        self._read_only = read_only

        if read_only:
            if str(self.db_path) != ":memory:" and not self.db_path.exists():
                raise FileNotFoundError(f"Database does not exist: {self.db_path}")
            self._get_conn()
            logger.info("Database opened read-only: %s", self.db_path)
            return

        conn = self._get_conn()
        conn.executescript(SCHEMA)
        conn.commit()
        logger.info("Database initialized: %s", self.db_path)

    @property
    def read_only(self) -> bool:
        """True when this handle was opened via `initialize(read_only=True)`."""
        return self._read_only

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    # --- Project management ---

    def upsert_project(
        self,
        project_key: str,
        name: str = "",
        lead: str | None = None,
        source: str = "zip",
    ) -> None:
        """Register a project if not already known."""
        conn = self._get_conn()
        conn.execute(
            """
            INSERT INTO projects (project_key, name, lead, source)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(project_key) DO UPDATE SET
                name = excluded.name,
                lead = excluded.lead
            """,
            (project_key, name, lead, source),
        )
        conn.commit()

    def update_project_synced_at(self, project_key: str) -> None:
        conn = self._get_conn()
        conn.execute(
            "UPDATE projects SET last_synced_at = ? WHERE project_key = ?",
            (_now_iso(), project_key),
        )
        conn.commit()

    def get_project_last_synced(self, project_key: str) -> str | None:
        conn = self._get_conn()
        row = conn.execute(
            "SELECT last_synced_at FROM projects WHERE project_key = ?",
            (project_key,),
        ).fetchone()
        return row["last_synced_at"] if row else None

    def count_issues(self) -> int:
        """Total number of issues in the database.

        Used to tell an empty first run apart from an environment error where
        the export ZIPs simply were not pulled onto the ingest machine.
        """
        conn = self._get_conn()
        row = conn.execute("SELECT COUNT(*) AS n FROM issues").fetchone()
        return int(row["n"]) if row else 0

    def get_all_known_projects(self) -> list[str]:
        """Return all project keys that have at least one issue."""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT DISTINCT project_key FROM issues ORDER BY project_key"
        ).fetchall()
        return [r["project_key"] for r in rows]

    # --- Issue management ---

    def get_issue_update_times(self) -> dict[str, str]:
        """``{issue_key: updated}`` of every stored issue, as the backup wrote it."""
        rows = self._get_conn().execute("SELECT issue_key, updated FROM issues").fetchall()
        return {r["issue_key"]: r["updated"] or "" for r in rows}

    def upsert_issue(
        self,
        project_key: str,
        issue_key: str,
        summary: str,
        full_text: str,
        extraction_version: int,
        issue_type: str = "",
        status: str = "",
        priority: str = "",
        description: str = "",
        reporter: str = "",
        assignee: str = "",
        resolution: str = "",
        created: str = "",
        updated: str = "",
        source: str = "zip",
    ) -> tuple[int, bool]:
        """Upsert an issue. Returns (db_id, text_changed).

        text_changed=True means embedded_text_hash was reset to NULL,
        triggering a re-embed on the next embedder pass.
        """
        conn = self._get_conn()
        new_hash = compute_text_hash(full_text)
        now = _now_iso()

        existing = conn.execute(
            "SELECT id, embedded_text_hash FROM issues WHERE issue_key = ?",
            (issue_key,),
        ).fetchone()

        if existing:
            db_id = existing["id"]
            old_hash = existing["embedded_text_hash"]
            text_changed = old_hash != new_hash if old_hash else True
            new_embed_hash = None if text_changed else old_hash

            conn.execute(
                """
                UPDATE issues SET
                    project_key = ?, issue_type = ?, status = ?, priority = ?,
                    summary = ?, description = ?, full_text = ?,
                    reporter = ?, assignee = ?, resolution = ?,
                    created = ?, updated = ?,
                    extraction_version = ?, embedded_text_hash = ?,
                    source = ?, ingested_at = ?
                WHERE id = ?
                """,
                (
                    project_key,
                    issue_type,
                    status,
                    priority,
                    summary,
                    description,
                    full_text,
                    reporter,
                    assignee,
                    resolution,
                    created,
                    updated,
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
                INSERT INTO issues
                    (project_key, issue_key, issue_type, status, priority,
                     summary, description, full_text,
                     reporter, assignee, resolution,
                     created, updated,
                     extraction_version, source, ingested_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_key,
                    issue_key,
                    issue_type,
                    status,
                    priority,
                    summary,
                    description,
                    full_text,
                    reporter,
                    assignee,
                    resolution,
                    created,
                    updated,
                    extraction_version,
                    source,
                    now,
                ),
            )
            db_id = cursor.lastrowid

        conn.commit()
        return db_id, text_changed

    def replace_comments(self, issue_key: str, comments: list[dict]) -> None:
        """Replace all comments for an issue. Each dict: comment_id, author, created, body."""
        conn = self._get_conn()
        conn.execute("DELETE FROM comments WHERE issue_key = ?", (issue_key,))
        for c in comments:
            conn.execute(
                """
                INSERT INTO comments (issue_key, comment_id, author, created, body)
                VALUES (?, ?, ?, ?, ?)
                """,
                (issue_key, c.get("comment_id"), c.get("author"), c.get("created"), c.get("body")),
            )
        conn.commit()

    def upsert_attachment(
        self,
        issue_key: str,
        attachment_id: str,
        file_name: str = "",
        mime: str = "",
        extracted_text: str = "",
    ) -> int:
        conn = self._get_conn()
        now = _now_iso()
        existing = conn.execute(
            "SELECT id FROM attachments WHERE issue_key = ? AND attachment_id = ?",
            (issue_key, attachment_id),
        ).fetchone()
        if existing:
            db_id = existing["id"]
            conn.execute(
                """
                UPDATE attachments SET
                    file_name = ?, mime = ?, extracted_text = ?, ingested_at = ?
                WHERE id = ?
                """,
                (file_name, mime, extracted_text, now, db_id),
            )
        else:
            cursor = conn.execute(
                """
                INSERT INTO attachments
                    (issue_key, attachment_id, file_name, mime, extracted_text, ingested_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (issue_key, attachment_id, file_name, mime, extracted_text, now),
            )
            db_id = cursor.lastrowid
        conn.commit()
        return db_id

    def replace_links(self, from_issue: str, links: list[tuple[str, str]]) -> None:
        """Replace links emanating from `from_issue`. Each tuple: (to_issue, link_type)."""
        conn = self._get_conn()
        conn.execute("DELETE FROM links WHERE from_issue = ?", (from_issue,))
        for to_issue, link_type in links:
            conn.execute(
                """
                INSERT OR IGNORE INTO links (from_issue, to_issue, link_type)
                VALUES (?, ?, ?)
                """,
                (from_issue, to_issue, link_type),
            )
        conn.commit()

    def replace_transitions(self, issue_key: str, transitions: list[dict]) -> None:
        """Replace all transitions for an issue. Each dict: from_status, to_status, at, by."""
        conn = self._get_conn()
        conn.execute("DELETE FROM transitions WHERE issue_key = ?", (issue_key,))
        for t in transitions:
            conn.execute(
                """
                INSERT INTO transitions (issue_key, from_status, to_status, at, by)
                VALUES (?, ?, ?, ?, ?)
                """,
                (issue_key, t.get("from_status"), t.get("to_status"), t.get("at"), t.get("by")),
            )
        conn.commit()

    # --- Media (harvested images) ---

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
        """Insert or refresh one media row (keyed by the sha256 media id).

        OCR text and caption are only overwritten when the new value is
        non-empty, so a re-ingest without a working Tesseract binary never
        wipes text harvested by an earlier run.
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
                ocr_text = CASE WHEN excluded.ocr_text != ''
                                THEN excluded.ocr_text ELSE media.ocr_text END,
                caption = CASE WHEN excluded.caption != ''
                               THEN excluded.caption ELSE media.caption END
            """,
            (media_id, ext, mime, byte_size, width, height, ocr_text, caption, _now_iso()),
        )
        conn.commit()

    def add_media_ref(
        self,
        media_id: str,
        ref_kind: str,
        ref_id: str,
        file_name: str,
        position: int | None = None,
    ) -> None:
        """Link a media id to the source it was harvested from."""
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

    def get_media(self, media_id: str) -> dict | None:
        """Return one media row, or None when the id is unknown."""
        conn = self._get_conn()
        row = conn.execute(
            "SELECT * FROM media WHERE media_id = ?",
            (media_id,),
        ).fetchone()
        return dict(row) if row else None

    def get_media_for_issue(self, issue_key: str) -> list[dict]:
        """Return the images harvested for one issue, in harvest order.

        Each row also carries the Jira-native numeric ``attachment_id``,
        resolved from the ``attachments`` table by (issue_key, file_name), the
        same subselect pattern as the Confluence agent's ``get_media_for_page``. The
        match is case-insensitive and duplicates are settled deterministically
        (lowest ``attachments.id`` wins). Images without a matching attachment
        row simply come back with ``attachment_id`` NULL.
        """
        conn = self._get_conn()
        rows = conn.execute(
            """
            SELECT m.media_id, m.ext, m.mime, m.byte_size, m.width, m.height,
                   m.caption, m.ocr_text, r.file_name, r.position,
                   (
                     SELECT a.attachment_id FROM attachments a
                     WHERE a.issue_key = r.ref_id
                       AND lower(a.file_name) = lower(r.file_name)
                     ORDER BY a.id LIMIT 1
                   ) AS attachment_id
            FROM media_refs r
            JOIN media m ON m.media_id = r.media_id
            WHERE r.ref_kind = 'issue' AND r.ref_id = ?
            ORDER BY COALESCE(r.position, 0), r.file_name
            """,
            (issue_key,),
        ).fetchall()
        return [dict(r) for r in rows]

    def count_media_refs(self, media_id: str) -> int:
        """How many distinct sources reference this image (corpus dedupe)."""
        return self.count_media_refs_bulk([media_id]).get(media_id, 0)

    def count_media_refs_bulk(self, media_ids: Iterable[str]) -> dict[str, int]:
        """Reference counts for a whole set of media ids in one query.

        The query-time boilerplate filter needs a count for every image in an
        answer; issuing one statement per image would mean a round-trip per
        image per request. Ids that carry no `media_refs` row are reported as
        0 so the caller never has to special-case a miss.

        Args:
            media_ids: iterable of sha256 media ids; duplicates are collapsed.

        Returns:
            dict mapping every requested media id → distinct-source count.
        """
        unique = list(dict.fromkeys(m for m in media_ids if m))
        counts: dict[str, int] = dict.fromkeys(unique, 0)
        if not unique:
            return counts

        conn = self._get_conn()
        for start in range(0, len(unique), _MAX_SQL_VARIABLES):
            batch = unique[start : start + _MAX_SQL_VARIABLES]
            placeholders = ",".join("?" * len(batch))
            rows = conn.execute(
                f"""
                SELECT media_id, COUNT(DISTINCT ref_kind || '|' || ref_id) AS n
                FROM media_refs
                WHERE media_id IN ({placeholders})
                GROUP BY media_id
                """,
                tuple(batch),
            ).fetchall()
            for row in rows:
                counts[row["media_id"]] = int(row["n"])
        return counts

    # --- Embedding management ---

    def mark_embedded(self, issue_db_id: int, embedding_version: int, text_hash: str) -> None:
        """Stamp an issue after successful embedding."""
        conn = self._get_conn()
        conn.execute(
            """
            UPDATE issues SET embedding_version = ?, embedded_text_hash = ?
            WHERE id = ?
            """,
            (embedding_version, text_hash, issue_db_id),
        )
        conn.commit()

    def get_issues_to_embed_for_project(
        self, project_key: str, target_embedding_version: int
    ) -> list[dict]:
        """Return issues that need (re-)embedding."""
        conn = self._get_conn()
        rows = conn.execute(
            """
            SELECT id, project_key, issue_key, summary, full_text,
                   status, updated, embedding_version, embedded_text_hash
            FROM issues
            WHERE project_key = ?
              AND full_text IS NOT NULL
              AND (
                embedding_version IS NULL
                OR embedding_version < ?
                OR embedded_text_hash IS NULL
              )
            ORDER BY id
            """,
            (project_key, target_embedding_version),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_issues_with_text_for_project(self, project_key: str) -> list[dict]:
        """Return all issues with full_text for a project (for full shard rebuild)."""
        conn = self._get_conn()
        rows = conn.execute(
            """
            SELECT id, project_key, issue_key, summary, full_text,
                   status, updated, embedded_text_hash, embedding_version
            FROM issues
            WHERE project_key = ? AND full_text IS NOT NULL
            ORDER BY id
            """,
            (project_key,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_projects_needing_embedding(self, target_embedding_version: int) -> list[str]:
        conn = self._get_conn()
        rows = conn.execute(
            """
            SELECT DISTINCT project_key FROM issues
            WHERE full_text IS NOT NULL
              AND (
                embedding_version IS NULL
                OR embedding_version < ?
                OR embedded_text_hash IS NULL
              )
            ORDER BY project_key
            """,
            (target_embedding_version,),
        ).fetchall()
        return [r["project_key"] for r in rows]

    def count_searchable_issues(self) -> list[dict]:
        """Per project: its key, its name, and how many of its issues are in the shard now.

        ``embedded_text_hash`` marks an issue whose current text is in the shard: a new or
        changed issue has none, and one without text an empty one.
        """
        conn = self._get_conn()
        rows = conn.execute(
            """
            SELECT p.project_key, p.name, COUNT(*) AS documents
            FROM issues i JOIN projects p ON p.project_key = i.project_key
            WHERE i.full_text IS NOT NULL AND i.embedded_text_hash != ''
            GROUP BY p.project_key, p.name
            """
        ).fetchall()
        return [dict(r) for r in rows]

    # --- Pipeline run tracking ---

    def start_pipeline_run(self, source: str) -> int:
        conn = self._get_conn()
        cursor = conn.execute(
            "INSERT INTO pipeline_runs (started_at, status, source) VALUES (?, 'running', ?)",
            (_now_iso(), source),
        )
        conn.commit()
        return int(cursor.lastrowid or 0)

    def finish_pipeline_run(
        self,
        run_id: int,
        issues_ingested: int = 0,
        issues_skipped: int = 0,
        issues_updated: int = 0,
        error_message: str | None = None,
    ) -> None:
        status = "failed" if error_message else "done"
        conn = self._get_conn()
        conn.execute(
            """
            UPDATE pipeline_runs SET
                finished_at = ?, status = ?,
                issues_ingested = ?, issues_skipped = ?, issues_updated = ?,
                error_message = ?
            WHERE id = ?
            """,
            (
                _now_iso(),
                status,
                issues_ingested,
                issues_skipped,
                issues_updated,
                error_message,
                run_id,
            ),
        )
        conn.commit()
