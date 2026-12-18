"""Redaction of text that leaves the machine: reports, error lines, a doctor's output.

The rules ``tools/diagnostics.py`` applies to its report, shared so every report a user can attach
to an issue is masked the same way: run-all's last-error lines, the diagnostics report, and the
status icon's "Run doctor" and "Collect diagnostics" reports (#283).

:class:`Redactor` masks the home folder (``~``), the checkout (``<repo>``), and the data folder
(``<data>``); any other user folder (``Users`` on a Windows drive, ``/Users``, ``/home``); the
account's user names as words; the organization in a ``OneDrive - <org>`` folder; the server and
share of a network (UNC) path; the server in ``host='…'`` and ``Host: …`` unless it is the
loopback; the account SIDs of Windows; the query string, fragment, and credentials of URLs, and
the query string after any path without a scheme (an access log's request line, ``url: /…``);
the name of a document file (``<document>.pdf``); secrets in ``key=value`` and ``"key": "value"``
form, ``Bearer`` and ``Basic`` credentials, JSON Web Tokens, well-known key prefixes, and any other
run of 32 or more key-like characters; and e-mail addresses.
:func:`withhold_or_redact` goes further for a log line: a line that names a field which may carry
a question, an answer, or document text, or that names a document file, is replaced by
:data:`PLACEHOLDER_WITHHELD`. :func:`redact_report` withholds the lines of a report that name a
document file and redacts the rest.

Standard library only: ``tools/diagnostics.py`` and ``tools/run-all.py`` import it before any
other part of the SDK is known to be importable.
"""

from __future__ import annotations

import contextlib
import getpass
import ipaddress
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

PLACEHOLDER_WITHHELD = (
    "<line withheld: may contain a question, an answer, document text, or a document's name>"
)
#: The first line of a report a user is asked to attach to an issue.
REPORT_HEADER = (
    "Read this report before you share it: masking is a safety net, not a guarantee. "
    "Remove anything private."
)

_URL_USERINFO = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^/\s@\"'<>]+@")
_URL_QUERY = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://[^\s?#\"'<>]*)[?#][^\s\"'<>]*")
# An access-log request line has no scheme: `"GET /ask?q=text HTTP/1.1"`.
_REQUEST_LINE = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)(\s+/[^\s?#]*)[?#]\S*")
_SECRET_KEY = (
    r"(?:access[_-]?token|refresh[_-]?token|id[_-]?token|token|api[_-]?key|apikey|secret|"
    r"client[_-]?secret|password|passwd|pwd|authorization|credential|private[_-]?key|"
    r"session[_-]?id|cookie)"
)
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(?<![A-Za-z0-9])([\"']?)(" + _SECRET_KEY + r")([\"']?)(\s*[=:]\s*)"
    r"((?:(?:Bearer|Basic)\s+)?(?:\"[^\"]*\"|'[^']*'|[^\s,;&\"'}\]]+))"
)
_BEARER = re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]+")
_BASIC = re.compile(r"\b(Basic)\s+[A-Za-z0-9+/=]{8,}")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")
_KEY_PREFIX = re.compile(
    r"\b(?:sk|pk|rk|ghp|gho|ghs|ghu|github_pat|xox[a-z]|AKIA|glpat)[-_A-Za-z0-9]{12,}"
)
# 32 or more base64url or hex characters in a row: a token, a key, a digest.
_LONG_RUN = re.compile(r"(?<![A-Za-z0-9_+\-])[A-Za-z0-9_+\-]{32,}(?![A-Za-z0-9_+\-])")
# A dot and a TLD that starts with a letter keep `python@3.14` and `pkg@1.0.0-alpha` intact.
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z][A-Za-z0-9-]*[A-Za-z0-9]")
# A user, group, or machine SID names an account and its domain or computer:
# S-1-5-21-<a>-<b>-<c>[-<rid>], and S-1-12-1-… for Microsoft Entra accounts. Well-known SIDs
# (S-1-5-18, S-1-5-32-544, S-1-3-4) are the same everywhere and stay.
_ACCOUNT_SID = re.compile(r"(?i)(?<![A-Za-z0-9_-])S-1-(?:5-21|12-1)(?:-\d{1,10}){3,4}(?![0-9-])")
# One folder name, which may hold spaces ("Jane Doe"): the words up to the next separator, quote,
# or line end are taken together; a name followed by other text is taken up to the first space.
_WIN_NAME = r"[^\\/\s\"'<>:*?|]+"
_WIN_FOLDER = rf"(?:{_WIN_NAME}(?: {_WIN_NAME})*(?=[\\/\"'\r\n]|$)|{_WIN_NAME})"
_POSIX_NAME = r"[^/\s\"'<>:]+"
_POSIX_FOLDER = rf"(?:{_POSIX_NAME}(?: {_POSIX_NAME})*(?=[/\"'\r\n]|$)|{_POSIX_NAME})"
_WINDOWS_USER_DIR = re.compile(r"(?i)([A-Za-z]:[\\/]{1,2}Users[\\/]{1,2})" + _WIN_FOLDER)
_POSIX_USER_DIR = re.compile(r"(?<![\w.])(/(?:Users|home))/" + _POSIX_FOLDER)
# A business OneDrive folder is named after the organization: "OneDrive - Example Org".
_ONEDRIVE_ORG = re.compile(r"(?i)(?<![A-Za-z0-9])(OneDrive ?- ?)" + _WIN_FOLDER)
# A network path names a server and a share: \\server\share\..., also as \\?\UNC\server\share,
# JSON-escaped (doubled backslashes), and with forward slashes (//server/share). Never after a
# drive letter's colon: that is a local path, escaped as in JSON.
_UNC = re.compile(
    r"(?i)(?<![\\A-Za-z0-9_:])((?:\\\\){1,2}(?:\?\\{1,2}UNC\\{1,2})?)"
    r"([^\\/\s\"'<>|?*:]+)(\\{1,2})([^\\/\s\"'<>|?*:]+)"
)
_UNC_FORWARD = re.compile(r"(?<![\w:/])//([^/\s\"'<>|?*:]+)/([^/\s\"'<>|?*:]+)")
# `host='intranet.example.test'` (urllib3), `Host: …` (an HTTP header), `hostname=…`.
_HOST_FIELD = re.compile(
    r"(?i)(?<![A-Za-z0-9])(host(?:name)?[\"']?\s*[=:]\s*)([\"']?)([^\s\"',;)\]}]+)"
)
# A query after a path without a scheme: `url: /sites/x?web=1`, `"GET /ask?q=text HTTP/1.1"`.
# Only the last segment is matched, so a long line with many slashes is still read once.
_PATH_QUERY = re.compile(r"(/[^\s?#\"'<>/]*)\?[^\s\"'<>]+")
# The name of a document: after a path separator the name may hold spaces ("Offer 2024.pdf").
# At most 255 characters (the longest file name), so a long line costs linear time.
_DOCUMENT_EXTENSIONS = (
    r"(?:pdf|docx?|xlsx?|pptx?|msg|eml|png|jpe?g|tiff?|gif|txt|md|csv|odt|ods|rtf|html?)"
)
_DOCUMENT_NAME = re.compile(
    r"(?i)(?:(?<=[\\/])[^\\/\"'<>|:*?\r\n]{1,255}|[^\s\\/\"'<>|:*?=,;()\[\]{}]{1,255})\.("
    + _DOCUMENT_EXTENSIONS
    + r")(?![A-Za-z0-9])"
)
# A log line with one of these field names may hold what a person typed or a document said.
_CONTENT_FIELD = re.compile(
    r"(?i)(?<![A-Za-z0-9])[\"']?(question|answer|query|prompt|messages?|content|text|snippet|"
    r"passage|excerpt|completion|document|body|input_value|input|detail)[\"']?\s*[=:]"
)
#: A user name shorter than this is not replaced as a word (it would garble ordinary text);
#: the home directory is replaced whatever the length.
MIN_USER_NAME_WORD = 3


def _is_local_host(value: str) -> bool:
    """True for a loopback or unspecified address, with or without a port: it names no server."""
    host = value.strip("[]")
    if value.startswith("["):
        host = value[1:].split("]", 1)[0]
    elif value.count(":") == 1:
        host = value.split(":", 1)[0]
    host = host.rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def _mask_host(match: re.Match[str]) -> str:
    prefix, quote, host = match.group(1), match.group(2), match.group(3)
    return prefix + quote + (host if _is_local_host(host) else "<host>")


def _mask_unc(match: re.Match[str]) -> str:
    prefix, server, separator = match.group(1), match.group(2), match.group(3)
    if server in (".", "?"):  # a named pipe (\\.\pipe) or a long local path: local
        return match.group(0)
    return f"{prefix}<host>{separator}<share>"


def _path_variants(path: str) -> list[str]:
    """The ways one path can appear in a log: as given, with forward slashes, JSON-escaped."""
    variants = [path]
    if "\\" in path:
        variants.append(path.replace("\\", "/"))
        variants.append(path.replace("\\", "\\\\"))
    return variants


def _path_pattern(path: str) -> re.Pattern[str] | None:
    text = path.rstrip("\\/")
    if not text or text in ("/", "~"):
        return None
    alternatives = sorted({re.escape(v) for v in _path_variants(text)}, key=len, reverse=True)
    return re.compile("(?i)(?:" + "|".join(alternatives) + r")(?=$|[\\/\s\"'<>:,;)\]}])")


class Redactor:
    """Masks what must not leave the machine; built for one report and applied to all of it."""

    def __init__(
        self,
        *,
        home: str | None = None,
        user_names: Sequence[str] = (),
        repo_root: str | None = None,
        data_dir: str | None = None,
    ) -> None:
        self._replacements: list[tuple[re.Pattern[str], str]] = []
        # Most specific first: the checkout and the data directory usually sit under the home.
        for path, replacement in ((repo_root, "<repo>"), (data_dir, "<data>"), (home, "~")):
            pattern = _path_pattern(path) if path else None
            if pattern is not None:
                self._replacements.append((pattern, replacement))
        names = {name for name in user_names if name and len(name) >= MIN_USER_NAME_WORD}
        self._user_pattern = (
            re.compile(
                r"(?i)(?<![A-Za-z0-9])(?:"
                + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
                + r")(?![A-Za-z0-9])"
            )
            if names
            else None
        )

    def redact(self, text: str) -> str:
        """Return ``text`` with paths, names, servers, SIDs, URL queries, and secrets masked."""
        text = _URL_USERINFO.sub(r"\1", text)
        text = _URL_QUERY.sub(r"\1", text)
        text = _REQUEST_LINE.sub(r"\1\2", text)
        text = _PATH_QUERY.sub(r"\1", text)
        text = _HOST_FIELD.sub(_mask_host, text)
        text = _UNC.sub(_mask_unc, text)
        text = _UNC_FORWARD.sub("//<host>/<share>", text)
        for pattern, replacement in self._replacements:
            text = pattern.sub(replacement, text)
        text = _WINDOWS_USER_DIR.sub(r"\1<user>", text)
        text = _POSIX_USER_DIR.sub(r"\1/<user>", text)
        text = _ONEDRIVE_ORG.sub(r"\1<org>", text)
        text = _DOCUMENT_NAME.sub(r"<document>.\1", text)
        if self._user_pattern is not None:
            text = self._user_pattern.sub("<user>", text)
        text = _ACCOUNT_SID.sub("<sid>", text)
        text = _SECRET_ASSIGNMENT.sub(r"\1\2\3\4<redacted>", text)
        text = _BEARER.sub(r"\1 <redacted>", text)
        text = _BASIC.sub(r"\1 <redacted>", text)
        text = _JWT.sub("<redacted>", text)
        text = _KEY_PREFIX.sub("<redacted>", text)
        text = _EMAIL.sub("<email>", text)
        return _LONG_RUN.sub("<redacted>", text)

    def redact_value(self, value: Any) -> Any:
        """Redact every string in a JSON-like structure (keys of mappings included)."""
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, Mapping):
            return {self.redact(str(key)): self.redact_value(item) for key, item in value.items()}
        if isinstance(value, list | tuple):
            return [self.redact_value(item) for item in value]
        return value


def current_user_names(env: Mapping[str, str], home: Path | None) -> list[str]:
    """The account's name as the OS, the environment, and the home folder name it."""
    names: list[str] = []
    for key in ("USER", "USERNAME", "LOGNAME"):
        names.append(env.get(key, "").strip())
    if home is not None:
        names.append(home.name)
    with contextlib.suppress(Exception):  # no account name available (container, odd platform)
        names.append(getpass.getuser())
    seen: dict[str, None] = {}
    for name in names:
        if name:
            seen.setdefault(name)
    return list(seen)


def make_redactor(
    env: Mapping[str, str], root: Path, data_dir: Path | None, home: Path | None = None
) -> Redactor:
    """A redactor for this machine: its home folder, account names, checkout, and data folder."""
    if home is None:
        try:
            home = Path.home()
        except RuntimeError:
            home = None
    return Redactor(
        home=str(home) if home is not None else None,
        user_names=current_user_names(env, home),
        repo_root=str(root),
        data_dir=str(data_dir) if data_dir is not None else None,
    )


def names_a_document(line: str) -> bool:
    """True when ``line`` holds a path or a file name with a document's extension."""
    return _DOCUMENT_NAME.search(line) is not None


def withhold_or_redact(line: str, redactor: Redactor, max_chars: int) -> str:
    """One log line, safe to show: withheld when it names a content field or a document file,
    else redacted."""
    if _CONTENT_FIELD.search(line) or names_a_document(line):
        return PLACEHOLDER_WITHHELD
    text = redactor.redact(line.rstrip("\r\n"))
    if len(text) > max_chars:
        return f"{text[:max_chars]}...[{len(text) - max_chars} more characters]"
    return text


def redact_report(text: str, redactor: Redactor) -> str:
    """A report a program printed (the doctor's), safe to show: each line that names a document
    file is withheld, every other line redacted."""
    lines = text.splitlines(keepends=True)
    shown: list[str] = []
    for line in lines:
        body = line.rstrip("\r\n")
        end = line[len(body) :]
        shown.append(
            (PLACEHOLDER_WITHHELD if names_a_document(body) else redactor.redact(body)) + end
        )
    return "".join(shown)
