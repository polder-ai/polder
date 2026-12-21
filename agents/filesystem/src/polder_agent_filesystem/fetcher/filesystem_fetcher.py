"""Recursive filesystem scanner for the configured source roots.

Network-share friendly: the scan itself only stats files (os.scandir gives
stat info for free); content hashing happens later and only for files whose
size/mtime fast-path says they may have changed.

Notes:
- symlinks/junctions are not followed by default (loop prevention)
- per-entry errors are logged and skipped; an unreachable ROOT raises, so a
  temporarily unmounted share never mass-marks its files as missing
- ``skip_dirs`` (the projects directory) is never entered, whatever the root:
  a user may pick a documents folder that contains Polder's data directory,
  and private project uploads must never land in the shared index
- a ``stop`` event (the agent server's shutdown) ends the walk with
  :class:`ScanStopped`, never with a partial list: a caller would take the files
  not walked yet for deleted ones
"""

import fnmatch
import logging
import os
import threading
from pathlib import Path, PurePath

from polder_agent_filesystem.config import SourceRootConfig, SourcesConfig
from polder_agent_filesystem.storage.models import ScannedFile

logger = logging.getLogger("filesystem.fetcher")


class RootUnavailableError(RuntimeError):
    """Raised when a configured (enabled) source root cannot be reached."""


class ScanStopped(Exception):
    """The caller's ``stop`` event was set during the walk; no result is returned."""


def _is_excluded(name: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in patterns)


def _is_name_excluded(name: str, patterns: list[str]) -> bool:
    """Match ``sources.exclude_patterns`` against an entry name, ignoring case.

    These patterns keep credential files out of the index ("*password*"), so
    "Passwords.xlsx" must match on every OS, not only on Windows where fnmatch
    already ignores case. The platform match runs first, so this only ever
    excludes MORE than before. Per-root excludes and include globs keep
    ``_is_excluded``: their behavior does not change.
    """
    if _is_excluded(name, patterns):
        return True
    folded = name.casefold()
    return any(fnmatch.fnmatchcase(folded, pat.casefold()) for pat in patterns)


#: Label for files without an extension in the "skipped" summary.
NO_EXTENSION = "(none)"


def log_unsupported_summary(skipped: dict[str, int]) -> None:
    """One INFO line: how many files had no enabled parser, and which extensions.

    Without it a ``.txt`` dropped into a root vanishes without a trace. One line
    per scan, never one per file: a share holds thousands of them.
    """
    if not skipped:
        return
    total = sum(skipped.values())
    detail = ", ".join(f"{ext} ({n})" for ext, n in sorted(skipped.items()))
    logger.info(
        "Skipped %d file(s) with an unsupported extension (no enabled parser): %s",
        total,
        detail,
    )


class _SkipDirs:
    """Directories the scan never enters (the projects directory, see ``ProjectsConfig``).

    Matched by identity, not by spelling: ``os.path.samefile`` compares device and inode (the
    file index on Windows), so a different case, a ``..`` detour, or a symlink to the same
    directory is still recognized. The cheap name test runs first, so only directories whose
    name matches pay for the extra stat calls.
    """

    def __init__(self, dirs: list[str] | None) -> None:
        self._dirs = [os.path.abspath(d) for d in dirs or [] if d]
        self._names = {os.path.basename(d).casefold() for d in self._dirs}

    def __bool__(self) -> bool:
        return bool(self._dirs)

    def matches(self, path: str) -> bool:
        """True when ``path`` is one of the skipped directories."""
        if os.path.basename(os.path.normpath(path)).casefold() not in self._names:
            return False
        for skip in self._dirs:
            try:
                if os.path.samefile(path, skip):
                    return True
            except OSError:
                # The skipped directory does not exist (yet): compare the spelling instead.
                if os.path.normcase(os.path.abspath(path)) == os.path.normcase(skip):
                    return True
        return False

    def contains(self, path: str) -> bool:
        """True when ``path`` is a skipped directory or lies anywhere below one.

        Checks the path as written and with its links resolved, so a symlink or junction
        that leads into a skipped directory counts as inside it.
        """
        for start in dict.fromkeys((os.path.abspath(path), os.path.realpath(path))):
            current = start
            while True:
                if self.matches(current):
                    return True
                parent = os.path.dirname(current)
                if parent == current:
                    break
                current = parent
        return False


def _creation_time(st: os.stat_result) -> float | None:
    """Filesystem creation time: st_birthtime where available (Windows,
    macOS, some BSDs); on Windows st_ctime is also creation time. POSIX
    without birthtime -> None (st_ctime means inode-change there)."""
    birth = getattr(st, "st_birthtime", None)
    if birth:
        return float(birth)
    if os.name == "nt":
        return float(st.st_ctime)
    return None


def scan_root(
    root: SourceRootConfig,
    sources: SourcesConfig,
    allowed_extensions: set[str],
    min_file_size_bytes: int = 0,
    *,
    include_globs: dict[str, list[str]] | None = None,
    glob_hits: dict[str, int] | None = None,
    skipped_unsupported: dict[str, int] | None = None,
    skip_dirs: list[str] | None = None,
    stop: threading.Event | None = None,
) -> list[ScannedFile]:
    """Walk one source root and return all candidate files.

    Raises :class:`ScanStopped` once ``stop`` is set (checked before each directory).

    ``skip_dirs`` are never entered (the projects directory): a root inside one
    yields no files at all, and one met during the walk is pruned with its subtree.

    Files whose extension is not in ``allowed_extensions`` are counted per
    extension in ``skipped_unsupported``. A caller that scans several roots
    passes one dict and logs the summary once; without it this function logs
    the summary for the root itself.

    ``include_globs`` maps an extension to an allowlist of fnmatch patterns
    against ``"<root_key>\\<relpath>"``. An extension absent from the mapping
    (or mapped to an empty list) is unrestricted. Filtering happens here rather
    than at parse time so a rejected file never becomes a database row, an
    LLM classification call, or a chunk in a shard.
    """
    root_path = Path(root.path)
    if not root_path.is_dir():
        raise RootUnavailableError(f"Source root '{root.key}' is not reachable: {root.path}")

    max_bytes = sources.max_file_size_mb * 1024 * 1024
    root_str = str(root_path)
    skipped_dirs = _SkipDirs(skip_dirs)
    if skipped_dirs and skipped_dirs.contains(root_str):
        logger.warning(
            "[%s] root lies inside the projects directory, which is never scanned: %s",
            root.key,
            root.path,
        )
        return []
    results: list[ScannedFile] = []
    stack: list[str] = [root_str]
    include_globs = include_globs or {}
    skipped_by_glob: dict[str, int] = {}
    kept_by_glob: dict[str, int] = {}
    oversized = 0
    own_summary = skipped_unsupported is None
    unsupported: dict[str, int] = {} if skipped_unsupported is None else skipped_unsupported

    while stack:
        if stop is not None and stop.is_set():
            raise ScanStopped
        current = stack.pop()
        try:
            entries = os.scandir(current)
        except OSError as e:
            logger.warning("Cannot list %s: %s", current, e)
            continue
        with entries:
            for entry in entries:
                name = entry.name
                if _is_name_excluded(name, sources.exclude_patterns):
                    continue
                # Per-root excludes match the root-relative path (fnmatch,
                # case-insensitive on Windows); an excluded dir is pruned
                # before descending, so its whole subtree is skipped.
                if root.exclude and _is_excluded(
                    os.path.relpath(entry.path, root_str), root.exclude
                ):
                    logger.info("[%s] excluded by root config: %s", root.key, entry.path)
                    continue
                try:
                    # A Windows junction is no symlink to Python, so is_dir(
                    # follow_symlinks=False) is True for it: without this
                    # check the scan would walk out of the root through one.
                    if not sources.follow_symlinks and entry.is_junction():
                        logger.info("[%s] junction not followed: %s", root.key, entry.path)
                        continue
                    if entry.is_dir(follow_symlinks=sources.follow_symlinks):
                        # A followed link is checked with its target resolved: its own name
                        # says nothing about where it leads.
                        linked = entry.is_symlink() or entry.is_junction()
                        if skipped_dirs and (
                            skipped_dirs.contains(entry.path)
                            if linked
                            else skipped_dirs.matches(entry.path)
                        ):
                            logger.info(
                                "[%s] projects directory not scanned: %s", root.key, entry.path
                            )
                            continue
                        stack.append(entry.path)
                        continue
                    if not entry.is_file(follow_symlinks=sources.follow_symlinks):
                        continue
                    ext = PurePath(name).suffix.lower().lstrip(".")
                    if ext not in allowed_extensions:
                        label = ext or NO_EXTENSION
                        unsupported[label] = unsupported.get(label, 0) + 1
                        continue
                    globs = include_globs.get(ext)
                    if globs:
                        probe = f"{root.key}\\{os.path.relpath(entry.path, root_str)}"
                        matched = next((g for g in globs if _is_excluded(probe, [g])), None)
                        if matched is None:
                            skipped_by_glob[ext] = skipped_by_glob.get(ext, 0) + 1
                            continue
                        kept_by_glob[ext] = kept_by_glob.get(ext, 0) + 1
                        if glob_hits is not None:
                            glob_hits[matched] = glob_hits.get(matched, 0) + 1
                    st = entry.stat(follow_symlinks=sources.follow_symlinks)
                except OSError as e:
                    logger.warning("Cannot stat %s: %s", entry.path, e)
                    continue
                if st.st_size < min_file_size_bytes:
                    continue
                # An oversized file is RETURNED, not dropped: the orchestrator
                # gives it a row with status='oversized' so it stays visible
                # and can be reconsidered later. Dropping it here would make it
                # indistinguishable from a deleted file (it would go 'missing')
                # and it would disappear from every count.
                skip_reason = None
                if st.st_size > max_bytes:
                    skip_reason = (
                        f"oversized: {st.st_size / 1024 / 1024:.1f} MB "
                        f"> sources.max_file_size_mb="
                        f"{sources.max_file_size_mb}"
                    )
                    oversized += 1
                abspath = os.path.abspath(entry.path)
                results.append(
                    ScannedFile(
                        root_key=root.key,
                        abspath=abspath,
                        relpath=os.path.relpath(abspath, str(root_path)),
                        extension=ext,
                        size_bytes=st.st_size,
                        mtime=st.st_mtime,
                        created=_creation_time(st),
                        skip_reason=skip_reason,
                    )
                )
    # One aggregate line per extension, never one per file: a nightly run over
    # a few hundred filtered files would otherwise bury everything else.
    for ext, n in sorted(skipped_by_glob.items()):
        logger.info(
            "[%s] %s: %d candidate(s) skipped by parsers.extensions.%s.include_globs, %d kept",
            root.key,
            ext,
            n,
            ext,
            kept_by_glob.get(ext, 0),
        )

    if oversized:
        logger.info(
            "[%s] %d file(s) over sources.max_file_size_mb=%d, "
            "kept as status='oversized' rather than dropped",
            root.key,
            oversized,
            sources.max_file_size_mb,
        )
    logger.info("[%s] scanned %d candidate files under %s", root.key, len(results), root.path)
    if own_summary:
        log_unsupported_summary(unsupported)
    return results


def scan_all_roots(
    sources: SourcesConfig,
    allowed_extensions: set[str],
    min_file_size_bytes: int = 0,
    *,
    include_globs: dict[str, list[str]] | None = None,
    skip_dirs: list[str] | None = None,
    stop: threading.Event | None = None,
) -> dict[str, list[ScannedFile]]:
    """Scan every enabled root. Returns {root_key: [ScannedFile, ...]}.

    ``skip_dirs`` are never entered under any root, and ``stop`` ends the scan with
    :class:`ScanStopped` (see :func:`scan_root`).
    """
    out: dict[str, list[ScannedFile]] = {}
    glob_hits: dict[str, int] = {}
    skipped_unsupported: dict[str, int] = {}
    for root in sources.roots:
        if not root.enabled:
            logger.info("[%s] disabled, skipped", root.key)
            continue
        out[root.key] = scan_root(
            root,
            sources,
            allowed_extensions,
            min_file_size_bytes,
            include_globs=include_globs,
            glob_hits=glob_hits,
            skipped_unsupported=skipped_unsupported,
            skip_dirs=skip_dirs,
            stop=stop,
        )
    log_unsupported_summary(skipped_unsupported)

    # A glob that matches nothing is almost always a renamed or moved folder.
    # Silence there would mean a whole category quietly stops being indexed,
    # which is the known cost of an allowlist, so say it out loud.
    for ext, globs in (include_globs or {}).items():
        for g in globs:
            if not glob_hits.get(g):
                logger.warning(
                    "include_glob matched no files: "
                    "parsers.extensions.%s.include_globs[%r]; "
                    "renamed or moved folder?",
                    ext,
                    g,
                )
    return out
