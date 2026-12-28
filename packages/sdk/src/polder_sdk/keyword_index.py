"""Keyword (BM25) index next to a dense shard, and reciprocal rank fusion (#296).

Dense retrieval averages a chunk into one vector, so an exact token such as an invoice
number, a year, or a surname barely moves it. A keyword index matches those tokens exactly.
This module holds the pieces every agent with a dense shard can share:

- :class:`KeywordIndex`: a SQLite FTS5 table whose rowid is the row of the chunk in the
  shard (its position in the shard's metadata records), ranked with FTS5's ``bm25()``. FTS5
  ships with the SQLite in Python's standard library; :func:`fts5_available` says whether this
  interpreter's SQLite has it.
- :func:`build_match_query`: turns a user's question into an FTS5 query. The question is
  data, never query syntax: it is split into word tokens, every token is quoted, and the
  quoted terms are joined with ``OR``. FTS5 operators in the question (``NEAR``, ``AND``,
  ``*``, ``-``, ``:``, ``^``, parentheses, quotes) end up as plain text or are dropped.
- :func:`exact_codes`: the codes in a question, such as an invoice number, for
  :meth:`KeywordIndex.search_phrase`, which finds that exact sequence only (#513).
- :func:`rrf_fuse`: reciprocal rank fusion of several ranked lists.

The on-disk file is a cache derived from the shard's records: it carries a format version and
a fingerprint of the texts it was built from. :meth:`KeywordIndex.load` refuses a file whose
version or fingerprint does not match, and the caller rebuilds it from the records. A loaded
index is copied into memory and the file closed at once, so a rebuild can replace the file
while a search process holds the index (Windows cannot replace an open file).
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import threading
from collections.abc import Callable, Hashable, Iterable, Sequence
from pathlib import Path

logger = logging.getLogger("polder_sdk.keyword_index")

#: Bump when the table layout or the tokenizer changes: older files are then rebuilt.
KEYWORD_INDEX_FORMAT_VERSION = 1

#: FTS5 tokenizer. ``remove_diacritics 2`` folds every diacritic, so "café" matches "cafe"
#: on either side. It splits on every non-alphanumeric character, so "INV-2024-0042" is
#: indexed as the tokens "inv", "2024", "0042".
TOKENIZER = "unicode61 remove_diacritics 2"

#: Default constant ``k`` of reciprocal rank fusion (Cormack et al., 2009).
DEFAULT_RRF_K = 60

#: Default cap on the number of terms taken from one question. Every term of an ``OR`` query
#: adds its whole posting list to the candidates SQLite ranks, so the cap bounds the cost of a
#: pasted wall of text.
DEFAULT_MAX_TERMS = 32

# Letters and digits only: the same characters unicode61 keeps. Underscores and every
# punctuation mark, FTS5 operators included, separate tokens and never reach the query.
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)

# What tells a code from an ordinary number, see exact_codes().
_DIGITS_RE = re.compile(r"[0-9]+")
_YEAR_RE = re.compile(r"(?:19|20)[0-9]{2}")
# A number with a unit or a word: "250GB", "1.500kg", "12.500m2", "365-dagen", "100th".
_QUANTITY_RE = re.compile(r"[0-9][0-9.,]*(?:-?[a-z]+|[A-Za-z]{1,3})[0-9²³]?")
_NUMBER_SEPARATORS = frozenset("-/_")

_TABLE = "chunks"
_INFO = "keyword_index_info"


def fts5_available() -> bool:
    """True when this interpreter's SQLite was built with FTS5."""
    try:
        with sqlite3.connect(":memory:") as conn:
            conn.execute("CREATE VIRTUAL TABLE probe USING fts5(x)")
        return True
    except sqlite3.OperationalError:
        return False


def fingerprint(texts: Iterable[str]) -> str:
    """Digest of the texts, in order, that an index is built from.

    The rowid of a keyword hit is a row in the shard, so an index is only usable for exactly
    the records it was built from; the fingerprint is how :meth:`KeywordIndex.load` tells.
    """
    digest = hashlib.sha256()
    count = 0
    for text in texts:
        digest.update(text.encode("utf-8", "surrogatepass"))
        digest.update(b"\x00")
        count += 1
    return f"{count}:{digest.hexdigest()}"


def _quote(term: str) -> str:
    """An FTS5 string: double quotes inside are doubled (the tokens hold none, but be exact)."""
    return '"' + term.replace('"', '""') + '"'


def build_match_query(text: str, max_terms: int = DEFAULT_MAX_TERMS) -> str | None:
    """An FTS5 ``MATCH`` expression for ``text``, or ``None`` when it has no usable term.

    Every whitespace-separated word yields its letter-and-digit tokens as quoted terms. A word
    made of several tokens ("INV-2024-0042", "t.b.v.") also yields them as one quoted phrase,
    so the exact sequence ranks above documents that only hold the parts. Single characters
    are dropped (they match nearly everything), duplicates are dropped, and at most
    ``max_terms`` terms are kept, in the order of the question. Terms are joined with ``OR``:
    BM25 then rewards the chunks that hold most of the rare ones.
    """
    cap = max(0, max_terms)
    terms: list[str] = []
    seen: set[str] = set()

    def add(term: str) -> None:
        if term not in seen and len(terms) < cap:
            seen.add(term)
            terms.append(term)

    # Stop tokenizing once the cap is reached: a pasted document costs no more than its start.
    for word in text.split():
        if len(terms) >= cap:
            break
        tokens = [t.lower() for t in _TOKEN_RE.findall(word)]
        if len(tokens) > 1:
            add(" ".join(tokens))
        for token in tokens:
            if len(token) > 1:
                add(token)
    if not terms:
        return None
    return " OR ".join(_quote(t) for t in terms)


def _is_exact_code(core: str, first_token: str, min_digits: int, min_number_digits: int) -> bool:
    """Whether ``core``, a word without the punctuation around it, is a code."""
    runs = [run for run in _DIGITS_RE.findall(core) if _YEAR_RE.fullmatch(run) is None]
    longest = max((len(run) for run in runs), default=0)
    if any(ch.isalpha() for ch in core):
        return longest >= min_digits and _QUANTITY_RE.fullmatch(core) is None
    if any(not ch.isalnum() and ch not in _NUMBER_SEPARATORS for ch in core):
        return False  # an amount, a time, a decimal number
    return longest >= min_number_digits or (
        _YEAR_RE.fullmatch(first_token) is not None and longest >= min_digits
    )


def exact_codes(text: str, *, min_digits: int, min_number_digits: int, max_codes: int) -> list[str]:
    """The codes in ``text``, such as an invoice number: at most ``max_codes``, in text order.

    Each is the word's tokens in lowercase, joined by spaces, for
    :meth:`KeywordIndex.search_phrase`. A word with letters ("INV-2024-0042") is a code when
    one of its digit runs has at least ``min_digits`` digits, unless it is a quantity
    ("250GB"). A word of digits only is one when it has a run of at least
    ``min_number_digits`` digits, or starts with a year and has another run of ``min_digits``
    ("2023-117"). A year on its own never counts, nor do amounts, dates, and times.
    """
    codes: list[str] = []
    for word in text.split():
        if len(codes) >= max_codes:
            break
        tokens = list(_TOKEN_RE.finditer(word))
        if not tokens:
            continue
        core = word[tokens[0].start() : tokens[-1].end()]
        if not _is_exact_code(core, tokens[0].group(), min_digits, min_number_digits):
            continue
        code = " ".join(token.group().lower() for token in tokens)
        if code not in codes:
            codes.append(code)
    return codes


class KeywordIndex:
    """An in-memory FTS5 index; rowid ``i`` is text ``i`` of the list it was built from.

    Thread-safe: searches from several threads share one connection under a lock.
    """

    def __init__(self, conn: sqlite3.Connection, fingerprint: str, rows: int) -> None:
        self._conn = conn
        self._lock = threading.Lock()
        self.fingerprint = fingerprint
        self.rows = rows

    @classmethod
    def build(cls, texts: Sequence[str]) -> KeywordIndex:
        """Index ``texts`` in memory; rowid ``i`` is ``texts[i]``."""
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        # Contentless: the shard's records hold the text, the index only needs the terms.
        conn.execute(
            f"CREATE VIRTUAL TABLE {_TABLE} USING fts5(text, content='', tokenize='{TOKENIZER}')"
        )
        conn.execute(f"CREATE TABLE {_INFO} (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        digest = fingerprint(texts)
        with conn:
            conn.executemany(f"INSERT INTO {_TABLE}(rowid, text) VALUES (?, ?)", enumerate(texts))
            conn.executemany(
                f"INSERT INTO {_INFO}(key, value) VALUES (?, ?)",
                [
                    ("format", str(KEYWORD_INDEX_FORMAT_VERSION)),
                    ("tokenizer", TOKENIZER),
                    ("fingerprint", digest),
                ],
            )
        return cls(conn, digest, len(texts))

    @classmethod
    def load(cls, path: Path, expected_fingerprint: str) -> tuple[KeywordIndex | None, str]:
        """Copy the index at ``path`` into memory when it is current.

        Returns ``(index, "")``, or ``(None, reason)`` when the file is missing, unreadable,
        of another format or tokenizer, or built from other texts than the fingerprint
        describes. The file is closed before this returns.
        """
        if not path.is_file():
            return None, "no keyword index on disk"
        try:
            src = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        except sqlite3.Error as exc:
            return None, f"keyword index unreadable ({type(exc).__name__})"
        try:
            try:
                info = dict(src.execute(f"SELECT key, value FROM {_INFO}").fetchall())
            except sqlite3.Error as exc:
                return None, f"keyword index unreadable ({type(exc).__name__})"
            if info.get("format") != str(KEYWORD_INDEX_FORMAT_VERSION):
                return None, (
                    f"keyword index format {info.get('format')!r}, "
                    f"expected {KEYWORD_INDEX_FORMAT_VERSION}"
                )
            if info.get("tokenizer") != TOKENIZER:
                return None, "keyword index tokenizer changed"
            if info.get("fingerprint") != expected_fingerprint:
                return None, "keyword index was built from other records than the shard holds"
            conn = sqlite3.connect(":memory:", check_same_thread=False)
            try:
                src.backup(conn)
            except sqlite3.Error as exc:
                conn.close()
                return None, f"keyword index unreadable ({type(exc).__name__})"
        finally:
            src.close()
        rows = int(expected_fingerprint.split(":", 1)[0])
        return cls(conn, expected_fingerprint, rows), ""

    def write(self, path: Path) -> None:
        """Write the index to ``path``, replacing a file that is there.

        Callers that need an atomic swap write to a temporary name and rename it.
        """
        path.unlink(missing_ok=True)
        dest = sqlite3.connect(path)
        try:
            with self._lock:
                self._conn.backup(dest)
        finally:
            dest.close()

    def search(
        self,
        query: str,
        limit: int,
        accept: Callable[[int], bool] | None = None,
        *,
        max_terms: int = DEFAULT_MAX_TERMS,
    ) -> list[tuple[int, float]]:
        """Up to ``limit`` ``(rowid, score)`` pairs for ``query``, best first.

        The score is the negated FTS5 ``bm25()``, so higher is better, as with a dense score.
        ``accept`` filters rowids before they count toward ``limit``: a filtered chunk never
        takes the place of one that passes, exactly as a filter on the dense side. A question
        without a usable term, or a query SQLite rejects, yields no hits.
        """
        if limit <= 0:
            return []
        match = build_match_query(query, max_terms)
        return [] if match is None else self._search(match, limit, accept)

    def search_phrase(
        self, phrase: str, limit: int, accept: Callable[[int], bool] | None = None
    ) -> list[tuple[int, float]]:
        """As :meth:`search`, but only texts that hold the words of ``phrase`` in sequence.

        ``phrase`` is quoted as one FTS5 string, so it is data here too, never query syntax.
        """
        if limit <= 0 or _TOKEN_RE.search(phrase) is None:
            return []
        return self._search(_quote(phrase), limit, accept)

    def _search(
        self, match: str, limit: int, accept: Callable[[int], bool] | None
    ) -> list[tuple[int, float]]:
        """The rows for an FTS5 ``MATCH`` expression, see :meth:`search`."""
        sql = (
            f"SELECT rowid, bm25({_TABLE}) FROM {_TABLE} "
            f"WHERE {_TABLE} MATCH ? ORDER BY bm25({_TABLE})"
        )
        params: tuple[str] | tuple[str, int] = (match,)
        if accept is None:
            # Without a filter the first ``limit`` rows are the answer: let SQLite stop there
            # instead of handing over every match.
            sql += " LIMIT ?"
            params = (match, limit)
        out: list[tuple[int, float]] = []
        with self._lock:
            try:
                cursor = self._conn.execute(sql, params)
                for rowid, rank in cursor:
                    if accept is not None and not accept(int(rowid)):
                        continue
                    out.append((int(rowid), -float(rank)))
                    if len(out) >= limit:
                        break
            except sqlite3.OperationalError as exc:
                # Never expected (every term is quoted); the dense side still answers. SQLite's
                # message can quote query terms, so it stays at debug level.
                logger.warning("Keyword search failed (%s); dense results only", type(exc).__name__)
                logger.debug("Keyword search error: %s", exc)
                return []
        return out

    def close(self) -> None:
        """Release the in-memory database."""
        with self._lock:
            self._conn.close()


def rrf_fuse[H: Hashable](
    rankings: Sequence[Sequence[H]], k: int = DEFAULT_RRF_K
) -> list[tuple[H, float]]:
    """Reciprocal rank fusion: ``score(d) = sum over lists of 1 / (k + rank)``, rank from 1.

    Each ranking lists keys best first; a key repeated within one ranking counts at its first
    place only. Returns every key once with its fused score, best first. Ties keep the order
    in which the keys first appear, earlier rankings first, so the result is deterministic.
    """
    if k < 0:
        raise ValueError("rrf k must be 0 or more")
    scores: dict[H, float] = {}
    for ranking in rankings:
        seen: set[H] = set()
        for rank, key in enumerate(ranking, start=1):
            if key in seen:
                continue
            seen.add(key)
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)
    order = {key: i for i, key in enumerate(scores)}
    return sorted(scores.items(), key=lambda item: (-item[1], order[item[0]]))
