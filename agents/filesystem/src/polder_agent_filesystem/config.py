"""Configuration loader for the filesystem agent.

Loads the agent's YAML configuration into typed dataclasses. Operational parameters (source
roots, domain taxonomy, parser toggles, thresholds, model names) live in the configuration file,
not in code.

Which file is loaded (the first match wins):

1. the path passed to :func:`load_config` (the ``--config`` option of every command);
2. the file named by the ``POLDER_FILESYSTEM_CONFIG`` environment variable;
3. with ``POLDER_DATA_DIR`` set, ``<data>/config/agents/filesystem/config.yaml`` (the copy
   ``tools/setup.py`` writes there; see :mod:`polder_sdk.paths`);
4. ``config.yaml`` in the agent directory (a local, gitignored copy of the example);
5. ``config.example.yaml`` in the agent directory, with a warning.

``${VAR}`` references are resolved with :func:`polder_sdk.env.resolve_env_refs`, so an unset
variable without a default stops the process. The active system profile is then applied with
:func:`polder_sdk.profile.apply_overlay`.

Relative paths in the file (taxonomy file, source roots, database, index, media and projects
directories, log files) resolve against the directory that holds the configuration file, so the
server, the pipeline, and the index rebuild see the same files regardless of their working
directory.

With ``POLDER_DATA_DIR`` set, the state the agent writes moves into the data directory instead:
the database, index shards, media and projects under ``<data>/index/filesystem`` and the log
files under ``<data>/logs/filesystem`` (a leading ``data/`` or ``logs/`` in the configured path
is dropped, so ``data/filesystem.db`` becomes ``<data>/index/filesystem/filesystem.db``).
Relative inputs (source roots, the taxonomy file) then resolve against the agent directory of
the installation, where the example configuration and its taxonomy ship. Absolute paths never
move.

Usage:
    from polder_agent_filesystem.config import load_config
    settings = load_config()
"""

from __future__ import annotations

import logging
import math
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from polder_agent_filesystem.uploads.names import is_reserved_device_name
from polder_sdk import libreoffice, ocr_choice, paths
from polder_sdk.env import resolve_env_refs
from polder_sdk.hybrid_search import HybridSearchConfig, validate_hybrid_config
from polder_sdk.locale import Catalog, load_catalog
from polder_sdk.net import require_loopback
from polder_sdk.profile import apply_overlay, project_root

logger = logging.getLogger("filesystem.config")

#: Key of a domain's ``names``: a language code, as the web app names its languages.
_LANGUAGE_CODE = re.compile(r"[a-z]{2}")

#: Package that ships the message catalogs (``locales/<language>/*.yaml``).
CATALOG_PACKAGE = "polder_agent_filesystem"
#: Environment variable that names the configuration file (step 2 of the load order).
ENV_CONFIG = "POLDER_FILESYSTEM_CONFIG"
#: Local configuration file in the agent directory (gitignored).
LOCAL_CONFIG_NAME = "config.yaml"
#: Example configuration shipped in the agent directory.
EXAMPLE_CONFIG_NAME = "config.example.yaml"
#: Component key of this agent in a system profile's ``components:`` block.
PROFILE_COMPONENT = "filesystem"
#: Language of UI strings and prompts when the configuration does not set ``language``.
DEFAULT_LANGUAGE = "en"
#: Name of this service in error messages (``server.host`` must be loopback).
SERVICE_NAME = "filesystem agent"


@dataclass
class PipelineConfig:
    name: str = "Polder filesystem agent"
    # Seconds between two progress writes to the run row (GET /status `index`); a phase
    # change is always written at once.
    progress_interval_s: float = 2.0


@dataclass
class SourceRootConfig:
    key: str = ""
    path: str = ""
    enabled: bool = True
    # Root-relative fnmatch patterns; matching folders and files are skipped entirely,
    # for example ["archive/old", "*.bak"].
    exclude: list[str] = field(default_factory=list)


@dataclass
class SourcesConfig:
    roots: list[SourceRootConfig] = field(default_factory=list)
    exclude_patterns: list[str] = field(default_factory=list)
    follow_symlinks: bool = False
    max_file_size_mb: int = 100


@dataclass
class DomainConfig:
    key: str = ""
    name: str = ""
    keywords: list[str] = field(default_factory=list)
    path_hints: list[str] = field(default_factory=list)
    # The name per UI language, written to read well inside a sentence, for the example questions
    # of the web app: {en: "human resources", nl: "personeelszaken"}. Not used to classify.
    names: dict[str, str] = field(default_factory=dict)


@dataclass
class DomainsConfig:
    fallback_domain: str = "GENERAL"
    known_file: str = ""  # external taxonomy file (see domains.example.yaml)
    known: list[DomainConfig] = field(default_factory=list)

    def keys(self) -> list[str]:
        return [d.key for d in self.known]


@dataclass
class RoutingConfig:
    fallback_all_domains: bool = True


#: Values of parsers.extensions.<ext>.method.
PARSER_METHODS: tuple[str, ...] = ("native", "libreoffice")


@dataclass
class ParserExtensionConfig:
    enabled: bool = True
    # doc/xls only: "native" = the built-in readers, "libreoffice" = opt-in pre-conversion
    # (needs parsers.libreoffice_path). Validated against PARSER_METHODS when loaded.
    method: str = "native"
    max_pages: int = 200  # pdf only
    max_rows_per_sheet: int = 2000  # xlsx and xls

    # --- Structured formats (xml/json/xsl/xslt) and html ---------------------
    # An EMPTY include_globs means NO restriction. Set it for extensions whose
    # corpus is mostly machine noise (build trees, record dumps) so only the
    # paths named here are scanned at all: a file that is never scanned gets no
    # database row, no LLM classification, and no chunk in a shard.
    include_globs: list[str] = field(default_factory=list)
    max_bytes_mb: int = 0  # 0 = fall back to sources.max_file_size_mb
    block_max_chars: int = 900  # emitted text is packed into blocks of this size
    max_depth: int = 20  # give up below this nesting level
    max_records: int = 5000  # stop after N records/leaves
    max_value_chars: int = 400  # truncate a single value at this length


@dataclass
class OcrConfig:
    """OCR for documents without text (scans, screenshots, vector PDFs), and for the scanned pages
    of a PDF that has text on other pages.

    Only consulted where the normal extraction chain yields no text. A missing
    Tesseract binary logs one warning and skips OCR; it never fails the run. Of
    ``languages`` the installed ones are used, with one warning about the others.
    """

    enabled: bool = False
    # Set by apply_ocr_choice: config.yaml itself says `enabled: false`, so the administrator's
    # switch cannot turn OCR on.
    off_in_config: bool = False
    engine: str = "tesseract"  # currently only "tesseract"
    tesseract_path: str = ""  # "" = the one in the Polder bundle, else through PATH
    languages: list[str] = field(default_factory=lambda: ["eng", "nld"])
    max_pages: int = 10  # OCR at most N pages of a PDF
    max_images: int = 20  # OCR at most N embedded images per docx/xlsx
    dpi: int = 300  # render resolution for PDF pages
    timeout_s: int = 60  # per-page/image Tesseract timeout
    min_chars: int = 25  # OCR output, or the text layer of a page, shorter than this is empty
    # Optional VLM second pass (Ollama vision model) over images whose
    # Tesseract result is too short to be useful. Tesseract ALWAYS stays the
    # first pass; the VLM only runs where it failed. Off by default: enabling it
    # changes full_text and therefore requires a PARSER_VERSIONS bump.
    vlm_enabled: bool = False
    vlm_host: str = "http://127.0.0.1:11434"
    vlm_model: str = "qwen3-vl:8b"
    vlm_min_tesseract_chars: int = 32  # stripped Tesseract text shorter than this triggers the VLM
    vlm_timeout_s: int = 120  # per-image VLM request timeout
    # Language of the short image description the VLM appends after the verbatim
    # transcription (the transcription itself is never translated). Changing it
    # changes full_text for VLM-processed images.
    vlm_description_language: str = "English"


@dataclass
class MediaConfig:
    """Embedded-image harvesting.

    Every parsed document's embedded raster images are stored content-addressed
    under ``dir`` (``polder_sdk.mediastore``) and referenced from ``full_text``
    with an image marker that carries an OCR excerpt, so the OCR content is
    embedded at the position where the image actually sits.

    The filters below are deliberately blunt: they exist to keep bullet points,
    logos, and 1x1 spacer GIFs out of the store, not to judge content.
    ``max_per_doc`` caps the harvest per document (mirrors
    ``parsers.ocr.max_images``, which caps the OCR-only fallback);
    ``max_per_source`` caps how many images one chunk may carry in an API answer.
    """

    dir: str = "data/media"  # relative paths resolve next to the config file
    min_bytes: int = 5120  # below this it is decoration, not content
    max_bytes: int = 10_485_760
    # Pixels, not bytes, decide what a decode costs: a flat 10000x7000 diagram
    # compresses well under max_bytes and still expands to hundreds of MB as
    # RGB, times max_concurrent_parse workers. See polder_sdk.imageguard.
    # 0 disables the ceiling.
    max_pixels: int = 80_000_000
    min_dimensions: int = 64  # width AND height must reach this
    allowed_ext: list[str] = field(default_factory=lambda: ["png", "jpg", "jpeg", "gif", "webp"])
    max_per_doc: int = 20  # harvest cap per document
    # Per-extension override of max_per_doc: a 200-page manual is almost
    # entirely screenshots, a spreadsheet is not. 0 = no override.
    max_per_doc_pdf: int = 40
    # When a PDF page has NO text layer AND no extractable image (the
    # CCITT/JBIG2 page scans that page.get_images() never surfaces), render the
    # page itself and harvest that as the page image. False turns it off.
    page_render_fallback: bool = True
    max_per_source: int = 4  # images[] cap per chunk in API answers
    # Query-time corpus dedupe: an image claimed by MORE than this many
    # sources is house style, not content, and is dropped from the images[] of
    # /search and /ask. 0 disables the filter. Applied on the way out, never
    # during ingest, so retuning it costs a restart instead of a re-ingest.
    boilerplate_ref_threshold: int = 20

    def cap_for(self, extension: str) -> int:
        """Harvest cap for one file extension.

        ``max_per_doc`` is the default; ``max_per_doc_pdf`` overrides it for
        PDFs. Legacy .doc/.xls resolve through the extension of the OOXML file
        LibreOffice converted them into, which is the format actually holding
        the images.
        """
        if extension.lower().lstrip(".") == "pdf" and self.max_per_doc_pdf > 0:
            return self.max_per_doc_pdf
        return self.max_per_doc


# Secret labels shared by the two key/value patterns in RedactionConfig.
# - No leading \b: Dutch compounds ("beheerwachtwoord", "Inlogwachtwoord")
#   carry the label at the END of the word. The short labels keep their own \b
#   so they never match inside a word.
# - The trailing \b keeps "wachtwoordbeleid" and "secretariaat" out; plurals
#   are spelled out instead.
_SECRET_LABELS = (
    r"(?:wachtwoord(?:en)?|passwords?|passwd|secrets?|geheim|api[ _-]?keys?|sleutel|"
    r"tokens?|credentials?|connectionstring|private[ _-]?key|passphrase|"
    r"toegangscodes?|pin[ _-]?codes?|\bpwd|\bpw|\bww)\b"
)
# From a table cell to the next one that is filled, in the same row: tables keep their empty cells
# ("password |  | value"). Never past the end of the line, where the next row starts.
_NEXT_CELL = r"[ \t]*\|(?:[ \t]*\|)*[ \t]*"
# What may stand behind a label in its cell: "**Password** |", "Password (admin): |".
_IN_BRACKETS = r"(?:[ \t]*\([^()|\n]{1,40}\))"
_LABEL_END = r"\*{0,3}" + _IN_BRACKETS + r"?\*{0,3}(?:[ \t]*[:=])?\*{0,3}"
# A cell that is a column heading and no secret, also next to "Password". Only words of the eight
# characters a secret needs (min_secret_len) matter behind a label; the shorter ones tell a header
# row from a row with values (secret_column_pattern). All other words in a cell behind a label count
# as its value: a password may be a word.
_COLUMN_NAME = (
    r"\*{0,3}(?:(?:user|account|login|log-?in|host|file|display|first|last|full)[ _-]?names?|"
    r"names?|naam|namen|(?:gebruikers|account|inlog|host|server|bestands|voor|achter)na(?:am|men)|"
    r"gebruikers?|users?|accounts?|logins?|e-?mail(?:[ -]?adres(?:sen)?|[ -]?address(?:es)?)?|"
    r"(?:ip|mac)[ -]?(?:adres|address)|ip|urls?|websites?|links?|hosts?|servers?|"
    r"syste(?:em|men|ms?)|applicaties?|applications?|apps?|databases?|apparat(?:en|uur)|"
    r"apparaat|devices?|services?|diensten|dienst|omgeving(?:en)?|environments?|"
    r"loca(?:tie|ties|tions?)|afdeling(?:en)?|departments?|eigena(?:ar|ren)|owners?|"
    r"beheerders?|contact(?:persoon|person)?|telefoon(?:nummers?)?|telephone|"
    r"phone(?:[ -]?numbers?)?|functies?|rol(?:len)?|roles?|types?|poort(?:en)?|ports?|"
    r"versies?|versions?|status|omschrijving(?:en)?|beschrijving(?:en)?|descriptions?|"
    r"opmerking(?:en)?|toelichting(?:en)?|comments?|remarks?|notes?|notities?|"
    r"(?:verloop|verval|wijzigings|start|eind)?dat(?:um|a|es?)|expir(?:es|y|ation)"
    r"(?:[ -]?date)?|expires on|(?:geldig|valid)[ -](?:tot|until)|verloopt(?: op)?|"
    r"(?:laatst )?gewijzigd(?: op)?|(?:last )?(?:changed|modified|updated)(?: on)?|"
    r"wachtwoord(?:en)?|passwords?|passphrases?|toegangscodes?|pin[ _-]?codes?|"
    r"(?:snmp )?communit(?:y|ies)(?: strings?)?|credentials?|secrets?|api[ _-]?keys?|tokens?)"
    r"\*{0,3}[ \t]*(?:\||$)"
)
# What makes a password something else than an ordinary word: a letter with a digit, or a sign of a
# password.
_NO_WORD = r"(?:(?=[^\s|]*\d)(?=[^\s|]*[^\W\d_])|(?=[^\s|]*[!@#$%^&?+=~]))"
# The same for a whole cell ("Wachtwoord wifi | x"). Dates, web and mail addresses are not one.
_SECRET_SHAPE = (
    r"(?!https?://|[^\s|@]+@[^\s|@]+\.[a-z]{2,}[ \t]*(?:\||$))"
    + _NO_WORD
    + r"(?=[^\s|]+[ \t]*(?:\||$))"
)
# Up to three words between a label and the end of its cell, none of which says that the cell is
# about passwords instead of holding one.
_LABEL_WORDS = (
    r"(?:[ \t]+(?!(?:policy|beleid|managers?|reset(?:ten)?|length|lengte|eisen|requirements?|"
    r"rules?|regels|expir\w*|verlo\w+|vergeten|forgotten|hints?|history|protect\w*|type|"
    r"is|wordt|and|en|or|of)\b)[^\W\d_][\w-]*){1,3}"
)
_YEAR = r"(?:19|20)\d\d[ \t]*(?:\||$)"
# A year next to "Pincode" is a heading when another year follows it, or when the row below starts
# with a code. On its own it can be the PIN.
_YEAR_HEADING = (
    r"(?:19|20)\d\d[ \t]*(?:\|[ \t]*" + _YEAR + r"|[^\n]{0,500}\n[ \t]*\|?[ \t]*\d{4,}[ \t]*\|)"
)


# The separator of a label in bold, "**Password:** x" or "**Password**: x". Such a label also opens
# a paragraph ("**Tokens:** Refresh tokens expire"), so the value must look like a secret or stand
# alone.
_BOLD_SEPARATOR = (
    r"(?:\*{1,3}[ \t]*[:=]|[ \t]*[:=][*_]{1,3}(?=\s))[ \t]*(?:\r?\n[ \t]*)?(?!https?://)"
    r"(?:" + _NO_WORD + r"|(?=[^\s|]+[ \t\r]*(?:[(|*]|$)))"
)


@dataclass
class RedactionConfig:
    """Secret redaction applied to every parser's output.

    Catches machine-shaped secrets reliably; a password written in prose far
    from its label is out of reach. Exclude such files with
    ``sources.exclude_patterns`` instead. The patterns live in configuration so
    they can be tuned without a code change, but changing them alters full_text
    WITHOUT a version bump, so a manual re-parse is required for the change to
    reach existing rows.

    Detection is multilingual on purpose: the patterns include English and
    Dutch secret labels ("wachtwoord" is "password") and the prose separators
    of both languages, because a document labels its secrets in its own
    language, whatever language the UI uses.
    """

    enabled: bool = True
    placeholder: str = "******"
    # The key name alone is decisive; the value is never inspected.
    # 'secret(?![a-z])' rather than bare 'secret': words such as "secretariat"
    # would otherwise be redacted, shredding a real document while protecting
    # nothing. The lookahead still matches 'clientSecret' (word ends) and
    # 'secret_key' (followed by '_').
    strong_key_pattern: str = (
        r"wachtwoord|password|passwd|\bpwd\b|\bpw\b|\bww\b|secret(?![a-z])|geheim|"
        r"api[_-]?key|apikey|token|credential|connectionstring|"
        r"private[_-]?key|passphrase|sleutel|community|toegangscode|pin[ _-]?code"
    )
    # Keys whose value is a number by nature (a PIN, a door code). Under these
    # keys an all-digit value of at least min_pin_len digits is the secret, so
    # the benign '\d+' rule that spares an ID column elsewhere does not apply.
    # Anchored at the END of the key: 'pincode_length', 'toegangscode_id' and
    # 'PinCodeHint' describe a code without holding one. Bare 'pin' must not
    # follow a letter, so 'spin' and 'gpioPin'-style words stay out; a short
    # GPIO 'pin' number stays below min_pin_len.
    numeric_key_pattern: str = r"(?:toegangscode|pin[ _-]?code|(?<![a-z])pin)s?$"
    min_pin_len: int = 4
    # These collide with ordinary documentation, so the VALUE must also look
    # secret-shaped. Every entry is anchored on BOTH sides: '\bauth' alone
    # matches 'author', '\bcert' matches 'certification', '\bkey' matches
    # 'keyboard'.
    weak_key_pattern: str = (
        r"\bkey\b|\blicentie\b|\blicen[cs]e\b|\bcert\b|\bhash\b|\bsalt\b|\bauth\b"
    )
    # Never redact these, whatever the key says (yes/no in English and Dutch,
    # numbers, ${VAR} placeholders, GUIDs).
    benign_value_pattern: str = (
        r"|true|false|ja|nee|null|none|\d+|\$\{[^}]*\}|"
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    )
    # A weak key's value must match this to count as a secret.
    secret_value_pattern: str = r"[A-Za-z0-9+/=_\-]{8,}"
    min_secret_len: int = 8
    value_shape_patterns: list[str] = field(
        default_factory=lambda: [
            # PEM private key block: the whole match is replaced. Spans lines (re.S). Never past the
            # start of a next block, or many of them without an end take quadratic time: a block
            # without an end goes up to that next one, when it holds a line of a key.
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
            r"(?:(?:(?!-----BEGIN [A-Z ]*PRIVATE KEY-----).)*?-----END [A-Z ]*PRIVATE KEY-----|"
            r"(?:(?!-----BEGIN [A-Z ]*PRIVATE KEY-----).)*?[A-Za-z0-9+/=]{40}"
            r"(?:(?!-----BEGIN [A-Z ]*PRIVATE KEY-----).)*(?=-----BEGIN [A-Z ]*PRIVATE KEY-----))",
            # JWT. The atomic group goes to the first "eyJ" of a run of its characters and to no
            # other one, which keeps the time linear; a later one would end at the same dot.
            r"(?<![A-Za-z0-9_-])(?>(?:[A-Za-z0-9_-]*?-)??(?=eyJ))"
            r"(?P<secret>eyJ[A-Za-z0-9_-]{10,}+\.[A-Za-z0-9_-]{10,}+\.[A-Za-z0-9_-]{10,}\b)",
            # ODBC/JDBC connection string password. The value class excludes
            # WHITESPACE, not just ';': a greedy [^;]+ swallows the rest of the
            # sentence when the string is quoted inside prose ("Password=X on
            # port 8080." would lose the port too). Cost: a password containing
            # a space is under-redacted, which beats destroying the sentence.
            r"(?:password|pwd)\s*=\s*(?P<secret>[^;\s\r\n\"']+)",
            # Credentials embedded in a URL.
            r"://[^/\s:@]+:(?P<secret>[^@\s/]+)@",
            # SNMP community strings are written with a plain space separator
            # ("snmp-server community <value>"), so they need their own
            # pattern: a bare space cannot go in the generic separator class
            # below without matching every sentence that mentions a password.
            # In the last cell of a row the value is not on the next line.
            r"\bcommunity(?:(?:[ \t]+strings?)?(?:[ \t]+(?:ro|rw|read-only|read-write)\b)?"
            + _LABEL_END
            + _NEXT_CELL
            + rf"(?!{_COLUMN_NAME})"
            + r"|[ \t]+|(?<!\| community)\s+)(?P<secret>[^\s|]\S{3,})",
            # key: value / key = value / table cells joined with " | ". After a
            # structural separator the value is always redacted, whatever it
            # looks like: a table cell or a config line holds data, not prose.
            # See _SECRET_LABELS for how the labels are anchored.
            # In a table the value is in the next filled cell ("password: |  | value"), unless
            # that is a heading too. With words behind the label ("password wifi | value") the
            # cell must look like a secret.
            _SECRET_LABELS
            + r"(?:"
            + _LABEL_END
            + _NEXT_CELL
            + rf"(?!{_COLUMN_NAME})|"
            + _LABEL_WORDS
            + _LABEL_END
            + _NEXT_CELL
            + _SECRET_SHAPE
            + r"|"
            + _BOLD_SEPARATOR
            + r"|\s*[:=]\s*)(?P<secret>[^\s|]\S{3,})",
            # The prose forms of English and Dutch documents ("the password is
            # X"), because that is how such documents are actually written.
            # Only here, the lookahead spares a letters-only first word that
            # starts with a LOWERCASE letter and is followed by punctuation or
            # by another word (optionally after a number): "is verlopen sinds
            # maandag", "is required.", "is minimaal 12 tekens" are prose. A
            # capitalized word is redacted ("is Zomertijd."), and so is a
            # lowercase one followed by a parenthesis or the end of the line.
            # (?-i:...) keeps the lowercase test case-sensitive although the
            # pattern compiles with re.I.
            _SECRET_LABELS + r"\s*(?: is | wordt )\s*"
            r"(?P<secret>(?!(?-i:[a-zß-öø-ÿ])[^\W\d_]*"
            r"(?:[.,;]|[ \t]+(?:\d+[ \t]+)?[^\W\d_]))\S{4,})",
            # Numeric access codes ("Pincode van de kluis: 8812"). The group is
            # named 'pin', not 'secret': a PIN is short and all digits, so the
            # min_secret_len and benign-value checks do not apply to it. Up to
            # four words (digits and parentheses allowed) may sit between label
            # and separator, and the code may start on the next line. A bare
            # 'pin' ("PIN: 8812") only counts with ':' or '=', since 'pin' is
            # also an ordinary English verb. In a table the code is in the next
            # filled cell ("Pincode | 8812", "PIN | 8812"); in lowercase a bare
            # 'pin' is a part there, with a price behind it.
            r"(?:(?:toegangscodes?|pin[ _-]?codes?)\b\*{0,3}(?:[ \t]+[\w()]+){0,4}?\*{0,3}"
            r"(?:[ \t]*(?::|=| is | wordt )\*{0,3}|(?=[ \t]*\|))|\bpin\b\*{0,3}[ \t]*[:=]\*{0,3}|"
            r"(?-i:(?<!\w)PINs?\b)" + _LABEL_END + r"(?=[ \t]*\|))"
            r"(?:" + _NEXT_CELL + r"|[ \t]*(?:\n[ \t]*)?)"
            rf"(?!{_YEAR_HEADING})(?P<pin>\d{{4,}}(?:[ -]\d{{2,}})*)\b",
        ]
    )
    # Table columns that hold secrets, by the end of their heading, and the headings that may stand
    # next to one. processor/redaction.py reads the tables with these; it says what a header is.
    secret_column_pattern: str = (
        r"wachtwoord(?:en)?|passwords?|passwd|api[ _-]?keys?|passphrases?|"
        r"community[ \t]+strings?|snmp[ \t]+community"
    )
    pin_column_pattern: str = r"toegangscodes?|pin[ _-]?codes?|(?-i:(?<!\w)PINs?)"
    column_name_pattern: str = _COLUMN_NAME
    # In such a column a value of min_cell_secret_len characters is hidden too, when it cannot be an
    # ordinary word ("hunter2"). A word ("geheim"), a number, or several words with a figure or a
    # sign in them are hidden only next to a column or a row with one of these headings (a list of
    # logins, not a comparison of login methods) and after a label with a colon ("Password: | x").
    min_cell_secret_len: int = 4
    login_heading_pattern: str = (
        r"(?:user|account|login|log-?in|host|server)[ _-]?names?|"
        r"(?:gebruikers|account|inlog|host|server)na(?:am|men)|gebruikers?|users?|accounts?|"
        r"logins?|hosts?|servers?|ip(?:[ -]?(?:adres|address))?"
    )
    # Short words in such a cell that say something about the password, or are a data type.
    no_secret_pattern: str = (
        r"n\.?v\.?t\.?|none|geen|leeg|empty|blank|unknown|idem|same|todo|default|expired|"
        r"weak|strong|zwak|sterk|vault|kluis|keepass|ldap|saml|oauth|string|text|varchar|char"
    )
    # How several words begin that are a remark, also with a figure in them ("min. 12 characters").
    remark_pattern: str = (
        r"(?:min|max|at least|ten ?minste|see|zie|ask|vraag|via|since|sinds|until|tot|expire|"
        r"verloopt|changed|gewijzigd|\d+ (?:char|teken))"
    )
    log_hits: bool = True  # counts and pattern names only, never the match


@dataclass
class ParsersConfig:
    extensions: dict[str, ParserExtensionConfig] = field(default_factory=dict)
    libreoffice_path: str = ""
    min_file_size_bytes: int = 128
    max_concurrent_parse: int = 1  # >1 = hash/parse/OCR in parallel worker processes
    # Every file is parsed in a child process (processor/isolation.py) that is ended when it
    # runs longer than file_timeout_s or uses more memory than file_memory_limit_mb (0 = no
    # memory cap). The file then becomes an error row that is not parsed again until it or its
    # parser version changes (or `polder-filesystem-pipeline --retry-failed`). Reading PDF tables
    # and OCR stop at half of file_timeout_s, so a long scan keeps the text read so far.
    file_timeout_s: float = 600.0
    file_memory_limit_mb: int = 2048
    ocr: OcrConfig = field(default_factory=OcrConfig)
    redaction: RedactionConfig = field(default_factory=RedactionConfig)

    def enabled_extensions(self) -> list[str]:
        return sorted(ext for ext, cfg in self.extensions.items() if cfg.enabled)


@dataclass
class ClassifierConfig:
    # "ollama" (the Ollama chat API) or "openai" (an OpenAI-compatible
    # /v1/chat/completions server such as llama-server). config.example.yaml,
    # and so a fresh install, sets "openai" (#51). This default stays "ollama"
    # so a config.yaml written before that, without a `backend` key, keeps
    # classifying as it did.
    backend: str = "ollama"
    ollama_host: str = "http://127.0.0.1:11434"
    # The model the backend selects. llama-server serves one model and ignores
    # the name, but it is still part of the classification cache key.
    model: str = "qwen3:14b"
    # backend "openai" only: the server's base URL (without /v1). Document
    # excerpts go there, so a non-loopback host is refused unless
    # openai_allow_remote is true.
    openai_base_url: str = "http://127.0.0.1:8005"
    openai_timeout_s: float = 120.0
    openai_allow_remote: bool = False
    temperature: float = 0.1
    max_tokens: int = 256
    confidence_threshold: float = 0.6
    max_concurrent_classify: int = 3
    # Runs in a row in which the classifier may fail on one file (a server that answers with an
    # error; an unreachable server does not count) before that file is stored in the fallback
    # domain as final, until its content changes. Until then each run tries it again.
    max_failed_classifications: int = 3
    excerpt_chars: int = 3000
    keyword_pre_pass: bool = True
    # Explicit context window per call. Without it Ollama allocates the model's
    # FULL declared window and multiplies the KV cache by OLLAMA_NUM_PARALLEL,
    # which can cost tens of GB for a window the classifier never uses. The
    # prompt is roughly 2,200 tokens, so 8192 leaves ample margin.
    # 0 = do not send.
    num_ctx: int = 8192
    # Constrain the LLM's `domain` field to the taxonomy through an Ollama JSON
    # schema instead of free-form `format="json"`. This makes an invalid key
    # impossible at the decoder rather than repairable afterwards. Turning it on
    # or off changes `domain` for files whose key _resolve_key could not repair,
    # which calls for a CLASSIFICATION_VERSION bump and a full
    # re-classification. Check the "Key resolution [domain]" log line first: if
    # `unresolved` is close to 0%, this buys nothing.
    structured_output: bool = False


@dataclass
class PotentialDomainsConfig:
    enabled: bool = True
    log_file: str = "logs/potential-domains.log"
    summary_file: str = "logs/potential-domains.csv"  # deduplicated review CSV; "" disables


@dataclass
class ScheduleConfig:
    enabled: bool = True
    cron: str = "0 1 * * *"
    run_on_startup: bool = False


@dataclass
class StorageConfig:
    database_path: str = "data/filesystem.db"
    keep_previous_generations: int = 1


@dataclass
class EmbeddingsConfig:
    model: str = "BAAI/bge-m3"
    device: str = "auto"
    max_seq_length: int = 384
    batch_size: int = 32
    chunk_max_chars: int = 2000
    chunk_overlap_chars: int = 200
    # Merge consecutive short paragraphs up to this many characters (0 = off). See
    # polder_sdk.chunking.pack_chunks; changing it re-embeds the affected documents.
    chunk_pack_chars: int = 0
    # A Mermaid diagram in a Markdown source (a ```mermaid block) up to this many characters
    # stays in one chunk, whatever chunk_max_chars says, so a question about the diagram
    # retrieves all of it (#362). A longer block is chunked like other text; 0 = never keep
    # whole. 6000 characters fits fusion's token_budget_per_source (2000 tokens) with a margin.
    # See polder_sdk.diagram_chunks; changing it re-embeds the affected documents.
    chunk_diagram_max_chars: int = 6000
    # Put the headings above a chunk and the file's date in its header, under the file name
    # (#297), so a question finds a passage by a word that only its heading has. See
    # polder_sdk.structure_chunks; changing it re-embeds nearly every chunk.
    chunk_context: bool = True
    index_dir: str = "data"
    index_prefix: str = "fsdocs"
    embed_in_pipeline: bool = False
    # Optional shared embedding server. When set, QUERY encoding goes over HTTP
    # and the local sentence-transformers model is not loaded (saves a few GB
    # per agent process). Empty = encode locally.
    service_url: str = ""
    # Route CORPUS embedding (the FAISS rebuild) through that same server so it
    # can be GPU-offloaded. Requires service_url. Off by default: it changes
    # which engine produces the vectors stored in the shard, so it is a
    # deliberate per-machine choice. See rag.embedder.get_corpus_embedder().
    service_for_rebuild: bool = False


@dataclass
class ResearchConfig:
    enabled: bool = True
    qa_backend: str = "auto"
    qa_inference_url: str = "http://127.0.0.1:8005"
    qa_inference_timeout_s: float = 120.0
    top_k: int = 5
    max_new_tokens: int = 300
    chunk_char_limit: int = 700
    auto_rebuild_index_after_pipeline: bool = True
    max_concurrent_research: int = 1


@dataclass
class RecencyBoostConfig:
    """Recent documents get a mild score bonus at search time.

    Metadata-only: no re-embedding is needed, so it can be tuned freely without
    a version bump.
    """

    enabled: bool = True
    weight: float = 0.1  # max multiplicative bonus for a brand-new document
    half_life_days: float = 365  # the bonus halves every N days of document age


@dataclass
class QuestionFiltersConfig:
    """A period or file type named in the question filters the search (#437).

    "The PDFs from 2024" searches only PDF files of 2024: the rules in
    ``rag/question_filter.py`` read the period and the file type (English and Dutch, no model
    call). A filter that would leave no hits is dropped for that search. Off: the question is
    searched as it reads, as before.
    """

    enabled: bool = True


@dataclass
class NeighborsConfig:
    """Neighboring chunks of a hit go into its text (small-to-big, #435).

    An answer that runs across two chunks, such as a list of steps or a table that continues,
    reaches the model whole: the previous and next chunks of the same document are merged into
    the hit's text, best hits first, without repeating the chunk overlap. A neighbor is never
    taken from another document, never one the search's filters would reject, and never one
    that is already a hit or another hit's neighbor. Off by default until the retrieval
    evaluation (#282) has measured it. No re-indexing is needed to switch it.
    """

    # Chunks taken on each side of a hit: 0 is off, 1 the previous and the next chunk.
    window: int = 0
    # At most this many characters added to one hit. A neighbor that does not fit is left
    # out whole, and the side stops there, so the text stays one continuous passage. Keep
    # chunk_max_chars plus this within the fusion service's token_budget_per_source.
    max_extra_chars: int = 2000


@dataclass
class SearchConfig:
    recency_boost: RecencyBoostConfig = field(default_factory=RecencyBoostConfig)
    hybrid: HybridSearchConfig = field(default_factory=HybridSearchConfig)
    question_filters: QuestionFiltersConfig = field(default_factory=QuestionFiltersConfig)
    neighbors: NeighborsConfig = field(default_factory=NeighborsConfig)


@dataclass
class LinksConfig:
    style: str = "file-uri"  # "file-uri" | "unc" | "drive"
    # Drive letter to UNC prefix, for example {"S:": "\\\\files.example.test\\share"}.
    drive_to_unc: dict[str, str] = field(default_factory=dict)
    # Any server-side path prefix to the path users should see, for example
    # {"/srv/shares/finance": "\\\\files.example.test\\finance"}. Hides the server's own
    # directory layout and makes links work for colleagues. The longest matching prefix wins.
    path_map: dict[str, str] = field(default_factory=dict)


@dataclass
class ServerConfig:
    # Loopback only: load_config refuses any other address. Only the API gateway listens on
    # the network.
    host: str = "127.0.0.1"
    port: int = 7777
    # Protects the operator endpoints (POST /v1/admin/run, /v1/admin/rebuild-index).
    # Empty disables those endpoints (they answer 403).
    api_key: str = ""


#: File types a project can hold (shared-types PROJECT_DOCUMENT_EXTENSIONS). No archives. The
#: legacy .doc/.xls are read by the built-in readers; project uploads never run LibreOffice.
PROJECT_EXTENSIONS: tuple[str, ...] = ("pdf", "docx", "xlsx", "txt", "md", "html", "doc", "xls")

#: The largest project upload any setting can allow, in MB (shared-types
#: PROJECT_MAX_FILE_SIZE_MB_CEILING). The API gateway sends the cap that applies with each upload
#: (the ``projects.maxFileSizeMb`` setting); ``projects.max_file_size_mb`` below is only the cap
#: of an upload that names none. The cap that applied is stored with the document, and the stored
#: file is held to it before it is read again (#403). The parsers get this ceiling, not
#: ``parsers.extensions``' ``max_bytes_mb``, so every upload the cap let in is also parsed; the
#: per-parse time and memory limits (``parsers.file_timeout_s``, ``file_memory_limit_mb``) still
#: apply.
PROJECT_MAX_FILE_SIZE_MB_CEILING = 100

#: ``projects.allowed_extensions`` as config.example.yaml shipped it in 0.1.0-beta.1 and beta.2.
#: First setup copied that file and updates keep it, so this exact list (same entries, same
#: order, after normalization) counts as never edited and gets the current default.
_SHIPPED_PROJECT_EXTENSIONS_BETA_2: tuple[str, ...] = ("pdf", "docx", "xlsx", "txt", "md", "html")


@dataclass
class ProjectsCalculationConfig:
    """Calculations over a project's documents (``POST /projects/{pid}/calculate``, #319).

    On by default, as a first version; ``enabled: false`` switches it off. The model
    (``research.qa_inference_url``, loopback only) turns the question into a request and, with
    ``explain``, writes a short text that the answer adds after the figures; it never sees
    document text or names. Values are read by code (an ``.xlsx`` from its stored file in a
    parse process, other types from their extracted text) and computed with ``Decimal``.
    """

    enabled: bool = True
    max_documents: int = 50  # documents per calculation; more is refused (too_many_documents)
    # The whole calculation, model calls included; below the gateway's own limit
    # (projects.calculateTimeoutMs) and Node's request timeout.
    time_limit_s: float = 120.0
    max_concurrent: int = 1  # calculations at the same time; one more answers 429
    max_text_chars_per_document: int = 2_000_000  # extracted text read per document
    max_matches_per_document: int = 20  # candidate lines per document; more is ambiguous
    max_columns_per_sheet: int = 200  # columns of an .xlsx sheet read (rows: parsers.extensions)
    display_decimals: int = 2  # at least this many decimals on display (more when a value has)
    percent_decimals: int = 1  # decimals of the percentage of a change
    request_max_tokens: int = 200  # the call that turns the question into a request
    # true: the model adds a short text after the figures the gateway writes; off by default
    explain: bool = False
    explain_max_tokens: int = 200
    explain_max_chars: int = 600  # a longer model explanation is replaced by the template
    model_timeout_s: float = 60.0  # per model call
    structured_output: bool = True  # json_schema response_format; false: json_object


@dataclass
class ProjectsConfig:
    """Projects: private document collections uploaded through the API gateway (ADR 0017).

    Each project lives in its own directory ``<dir>/<project id>/`` with its own database,
    shard, stored files and media, apart from the shared domain shards: a project never shows
    up in a domain search, and uploads are never classified. The pipeline's scan always skips
    ``dir``, even when a source root contains it. The routes need the per-run token in
    ``POLDER_FILESYSTEM_PROJECTS_TOKEN``; without it they answer 503.
    """

    enabled: bool = True
    dir: str = "data/projects"  # relative paths resolve like the other data paths
    # The largest upload of a request that names no cap (the gateway always sends its setting),
    # enforced while the body streams; at most PROJECT_MAX_FILE_SIZE_MB_CEILING.
    max_file_size_mb: int = 25
    allowed_extensions: list[str] = field(default_factory=lambda: list(PROJECT_EXTENSIONS))
    max_concurrent_jobs: int = 1  # ingest subprocesses running at the same time
    job_timeout_s: int = 600  # per pending document; an ingest job running longer is killed
    max_attempts: int = 3  # failed jobs a document may take part in before it ends failed
    shard_cache_size: int = 8  # project shards the server keeps in memory (least recent out)
    calculation: ProjectsCalculationConfig = field(default_factory=ProjectsCalculationConfig)
    # Incognito sessions (ADR 0020): one directory per session, laid out like a project. Wiped
    # whole at every start; never scanned, never searched by a domain or project question.
    ephemeral_dir: str = "data/ephemeral"


@dataclass
class UploadsConfig:
    """Uploads into the shared documents folder from the chat input (ADR 0020, #251).

    The API gateway streams an administrator's upload to ``PUT /uploads/{id}`` (the projects
    bearer token, so uploads are off whenever projects are). The agent writes it into
    ``subfolder`` of the first enabled source root under a name it generates, and queues a normal
    pipeline run. ``dir`` holds the agent's record of what it wrote and the staging area of an
    upload in progress; it resolves like the other data paths.

    Not in config.example.yaml: the code defaults apply until an administrator adds the section.
    """

    subfolder: str = "Polder uploads"
    dir: str = "data/uploads"


#: Characters Windows forbids in a path component, checked in ``uploads.subfolder``.
_WINDOWS_FORBIDDEN = frozenset('<>:"|?*')


def _build_uploads(
    data: Any,
    state: Callable[[str], str],
    projects_dir: str,
    roots: list[SourceRootConfig],
) -> UploadsConfig:
    """Validate the ``uploads:`` section; ``subfolder`` must stay below the first root.

    ``subfolder`` is one or more folder names separated by ``/`` (or ``\\``): no absolute path,
    no drive, no ``.`` or ``..``, no character Windows forbids, no control character, and no
    name that ends in a dot or a space. ``dir`` must not be the projects directory or lie in it,
    and must neither lie in nor contain an enabled source root: the scan would otherwise index
    the records and the staging files.
    """
    uploads = _build_dataclass(UploadsConfig, data if isinstance(data, dict) else None)
    raw = str(uploads.subfolder if uploads.subfolder is not None else "").strip()
    parts = raw.replace("\\", "/").split("/")
    problem = None
    if not raw:
        problem = "is empty"
    elif raw.startswith(("/", "\\")) or (len(raw) > 1 and raw[1] == ":"):
        problem = "is an absolute path"
    else:
        for part in parts:
            if part in ("", ".", ".."):
                problem = "has an empty, '.' or '..' folder name"
            elif any(c in _WINDOWS_FORBIDDEN or ord(c) < 32 or ord(c) == 127 for c in part):
                problem = "has a character Windows does not allow in a folder name"
            elif part != part.rstrip(". "):
                problem = "has a folder name that ends in a dot or a space"
            elif is_reserved_device_name(part):
                problem = "has a folder name Windows reserves for a device (such as CON or COM1)"
            if problem:
                break
    if problem:
        raise ValueError(f"uploads.subfolder {problem}: name a folder below the first root")
    uploads.subfolder = "/".join(parts)
    uploads.dir = state(str(uploads.dir or UploadsConfig.dir))
    own = Path(uploads.dir).resolve()
    if _inside(own, Path(projects_dir).resolve()):
        raise ValueError("uploads.dir must not be the projects directory or lie inside it")
    for position, root in enumerate(roots, start=1):
        if not (root.enabled and root.path):
            continue
        root_path = Path(root.path).resolve()
        if _inside(own, root_path) or _inside(root_path, own):
            raise ValueError(
                f"uploads.dir must not lie inside, or contain, the source root "
                f"{root.key or f'root-{position}'}: move it out of the indexed folders"
            )
    return uploads


@dataclass
class LoggingConfig:
    level: str = "INFO"
    format: str = "json"
    file: str = "logs/filesystem.log"
    max_bytes: int = 10_485_760
    backup_count: int = 5


@dataclass
class Settings:
    # Language of UI strings and LLM prompts: selects locales/<language>/ in this package.
    language: str = DEFAULT_LANGUAGE
    pipeline: PipelineConfig = field(default_factory=PipelineConfig)
    sources: SourcesConfig = field(default_factory=SourcesConfig)
    domains: DomainsConfig = field(default_factory=DomainsConfig)
    routing: RoutingConfig = field(default_factory=RoutingConfig)
    parsers: ParsersConfig = field(default_factory=ParsersConfig)
    media: MediaConfig = field(default_factory=MediaConfig)
    classifier: ClassifierConfig = field(default_factory=ClassifierConfig)
    potential_domains: PotentialDomainsConfig = field(default_factory=PotentialDomainsConfig)
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    embeddings: EmbeddingsConfig = field(default_factory=EmbeddingsConfig)
    research: ResearchConfig = field(default_factory=ResearchConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    links: LinksConfig = field(default_factory=LinksConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    projects: ProjectsConfig = field(default_factory=ProjectsConfig)
    uploads: UploadsConfig = field(default_factory=UploadsConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    # File these settings were loaded from; set by load_config(), never read from YAML.
    # Subprocesses (the index rebuild) receive it so they load the same configuration.
    source_path: str = ""


def message_catalog(language: str = DEFAULT_LANGUAGE) -> Catalog:
    """The agent's message catalog (UI strings and prompts) for ``language``."""
    return load_catalog(CATALOG_PACKAGE, language)


def available_languages() -> list[str]:
    """Languages this package ships a message catalog for, sorted."""
    base = resources.files(CATALOG_PACKAGE).joinpath("locales")
    if not base.is_dir():
        return []
    return sorted(
        entry.name.removesuffix(".yaml")
        for entry in base.iterdir()
        if entry.is_dir() or entry.name.endswith(".yaml")
    )


def agent_dir() -> Path:
    """Directory that holds this agent's ``config.yaml`` and ``config.example.yaml``.

    In a source checkout (editable installs included) that is ``agents/filesystem/``, found
    relative to this module. Otherwise it is ``<project root>/agents/filesystem``, where the
    project root comes from :func:`polder_sdk.profile.project_root` (``POLDER_ROOT``, or the
    nearest ancestor of the working directory that has a ``profiles/`` directory).
    """
    checkout = Path(__file__).resolve().parents[2]
    if (checkout / EXAMPLE_CONFIG_NAME).is_file():
        return checkout
    return project_root() / "agents" / "filesystem"


def resolve_config_path(
    explicit: str | Path | None = None, *, directory: Path | None = None
) -> Path:
    """Pick the configuration file according to the load order in the module docstring.

    Args:
        explicit: a path given by the caller; relative paths resolve against the working
            directory, like any command-line path.
        directory: the agent directory to look in for steps 3 and 4 (default: :func:`agent_dir`).

    Raises:
        FileNotFoundError: if no step yields a file. An explicit or environment path that
            does not exist is reported by :func:`load_config`.
    """
    if explicit:
        return Path(explicit)
    from_env = os.environ.get(ENV_CONFIG, "").strip()
    if from_env:
        return Path(from_env)
    in_data_dir = paths.agent_config_file(PROFILE_COMPONENT)
    if in_data_dir is not None and in_data_dir.is_file():
        return in_data_dir
    base = directory if directory is not None else agent_dir()
    local = base / LOCAL_CONFIG_NAME
    if local.is_file():
        return local
    example = base / EXAMPLE_CONFIG_NAME
    if example.is_file():
        logger.warning(
            "No %s in %s and %s is not set: using the example configuration %s. "
            "Copy it to %s and adjust it for this installation.",
            LOCAL_CONFIG_NAME,
            base,
            ENV_CONFIG,
            example,
            in_data_dir or local,
        )
        return example
    raise FileNotFoundError(
        f"No configuration found: pass --config, set {ENV_CONFIG}, or create {local} "
        f"(for example by copying {EXAMPLE_CONFIG_NAME})"
    )


def _build_dataclass(cls: Any, data: dict[str, Any] | None) -> Any:
    """Build a dataclass from a dict, ignoring unknown keys."""
    if data is None:
        return cls()
    valid_fields = {f.name for f in cls.__dataclass_fields__.values()}
    filtered = {k: v for k, v in data.items() if k in valid_fields}
    return cls(**filtered)


#: The extensions the administrator's LibreOffice switch decides.
LEGACY_OFFICE_EXTENSIONS: tuple[str, ...] = ("doc", "xls")


def apply_libreoffice_choice(parsers: ParsersConfig, config_path: Path) -> None:
    """Apply the administrator's LibreOffice switch (``libreoffice.json`` next to the config).

    On: ``parsers.libreoffice_path`` is the stored program and ``doc``/``xls`` use
    ``method: libreoffice`` (the program is checked again before every conversion, see
    ``parser_registry``). Off: ``doc``/``xls`` use the built-in readers whatever ``config.yaml``
    says. No file: ``config.yaml`` decides. A damaged file is ignored with a warning, so the
    built-in readers or ``config.yaml`` stay in charge. See :mod:`polder_sdk.libreoffice`.
    """
    try:
        choice = libreoffice.read_choice(libreoffice.choice_file(config_path))
    except libreoffice.LibreOfficeError as exc:
        logger.warning("Ignoring the LibreOffice switch: %s", exc)
        return
    if choice is None:
        return
    if choice.enabled:
        parsers.libreoffice_path = choice.path
    for ext in LEGACY_OFFICE_EXTENSIONS:
        cfg = parsers.extensions.get(ext)
        if cfg is not None:
            cfg.method = "libreoffice" if choice.enabled else "native"


def apply_ocr_choice(ocr: OcrConfig, data: dict[str, Any] | None, config_path: Path) -> None:
    """Apply the administrator's OCR switch (``ocr.json`` next to the config).

    ``enabled: false`` in ``config.yaml`` (``data``) always wins. Otherwise the switch decides,
    and without one ``config.yaml`` does. A damaged file is ignored with a warning. See
    :mod:`polder_sdk.ocr_choice`.
    """
    ocr.off_in_config = "enabled" in (data or {}) and not ocr.enabled
    if ocr.off_in_config:
        return
    try:
        choice = ocr_choice.read_choice(ocr_choice.choice_file(config_path))
    except ocr_choice.OcrChoiceError as exc:
        logger.warning("Ignoring the OCR switch: %s", exc)
        return
    if choice is not None:
        ocr.enabled = choice


def _build_extension(ext: str, data: dict[str, Any] | None) -> ParserExtensionConfig:
    """One ``parsers.extensions.<ext>`` entry, with ``method`` checked and normalized."""
    cfg: ParserExtensionConfig = _build_dataclass(ParserExtensionConfig, data)
    method = str(cfg.method).strip().lower()
    if method not in PARSER_METHODS:
        raise ValueError(
            f"parsers.extensions.{ext}.method must be one of {list(PARSER_METHODS)}, "
            f"got {cfg.method!r}"
        )
    cfg.method = method
    return cfg


def _parse_timeout(value: Any) -> float:
    """``parsers.file_timeout_s``: a finite number of seconds above 0 (default when absent)."""
    if value is None:
        return ParsersConfig.file_timeout_s
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        seconds = math.nan
    if isinstance(value, bool) or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(f"parsers.file_timeout_s must be a number above 0, got {value!r}")
    return seconds


def _parse_memory_limit(value: Any) -> int:
    """``parsers.file_memory_limit_mb``: a whole number of megabytes, 0 for no cap."""
    if value is None:
        return ParsersConfig.file_memory_limit_mb
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(
            f"parsers.file_memory_limit_mb must be a whole number of 0 or more, got {value!r}"
        )
    return value


def _anchor(value: str, base: Path) -> str:
    """Resolve a relative path from the configuration file against ``base``."""
    if not value or value == ":memory:":
        return value
    path = Path(value)
    return value if path.is_absolute() else str(base / path)


def _validate_language(value: Any) -> str:
    """Normalize ``language`` and make sure a catalog exists for it."""
    language = str(value or DEFAULT_LANGUAGE).strip().lower()
    available = available_languages()
    if language not in available:
        raise ValueError(
            f"language {language!r} has no message catalog; available: {', '.join(available)}"
        )
    return language


def _inside(path: Path, ancestor: Path) -> bool:
    """True when ``path`` is ``ancestor`` or lies below it (both resolved)."""
    return path == ancestor or ancestor in path.parents


def _build_calculation(data: Any) -> ProjectsCalculationConfig:
    """Validate ``projects.calculation``; a missing or empty section gives the defaults."""
    calc = _build_dataclass(ProjectsCalculationConfig, data if isinstance(data, dict) else None)
    for name in ("enabled", "explain", "structured_output"):
        value = getattr(calc, name)
        if not isinstance(value, bool):
            raise ValueError(f"projects.calculation.{name} must be true or false")
    for name in (
        "max_documents",
        "max_concurrent",
        "max_text_chars_per_document",
        "max_matches_per_document",
        "max_columns_per_sheet",
        "request_max_tokens",
        "explain_max_tokens",
        "explain_max_chars",
    ):
        value = int(getattr(calc, name))
        if value < 1:
            raise ValueError(f"projects.calculation.{name} must be at least 1")
        setattr(calc, name, value)
    for name in ("display_decimals", "percent_decimals"):
        value = int(getattr(calc, name))
        if not 0 <= value <= 10:
            raise ValueError(f"projects.calculation.{name} must be between 0 and 10")
        setattr(calc, name, value)
    for name in ("time_limit_s", "model_timeout_s"):
        seconds = float(getattr(calc, name))
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError(f"projects.calculation.{name} must be a number above 0")
        setattr(calc, name, seconds)
    return calc


def _build_projects(
    data: Any, state: Callable[[str], str], media_dir: str, index_dir: str
) -> ProjectsConfig:
    """Validate the ``projects:`` section and resolve its directory like the other data paths.

    The directory must be a place of its own: never the media store (whose ``GET /v1/media`` route
    is unauthenticated) and never the domain index directory itself, nor a parent of either.
    """
    section = dict(data) if isinstance(data, dict) else {}
    calculation = _build_calculation(section.pop("calculation", None))
    projects = _build_dataclass(ProjectsConfig, section)
    projects.calculation = calculation
    extensions = [str(ext).strip().lower().lstrip(".") for ext in projects.allowed_extensions]
    if tuple(extensions) == _SHIPPED_PROJECT_EXTENSIONS_BETA_2:
        extensions = list(PROJECT_EXTENSIONS)
        # A warning, like the example-config notice above: load_config runs before
        # setup_logging, so only WARNING and up reach the console here.
        logger.warning(
            "projects.allowed_extensions is the list an earlier release shipped: using the "
            "current default (%s). Reorder the list to keep it as written.",
            ", ".join(PROJECT_EXTENSIONS),
        )
    unknown = sorted(set(extensions) - set(PROJECT_EXTENSIONS))
    if unknown or not extensions:
        raise ValueError(
            f"projects.allowed_extensions must be a non-empty subset of "
            f"{list(PROJECT_EXTENSIONS)}; unknown: {unknown}"
        )
    projects.allowed_extensions = list(dict.fromkeys(extensions))
    if int(projects.max_file_size_mb) < 1:
        raise ValueError("projects.max_file_size_mb must be at least 1")
    for name in ("max_concurrent_jobs", "job_timeout_s", "max_attempts", "shard_cache_size"):
        value = int(getattr(projects, name))
        if value < 1:
            raise ValueError(f"projects.{name} must be at least 1")
        setattr(projects, name, value)
    projects.max_file_size_mb = int(projects.max_file_size_mb)
    if projects.max_file_size_mb > PROJECT_MAX_FILE_SIZE_MB_CEILING:
        logger.warning(
            "projects.max_file_size_mb is above %d: using %d MB, the most a project file can have.",
            PROJECT_MAX_FILE_SIZE_MB_CEILING,
            PROJECT_MAX_FILE_SIZE_MB_CEILING,
        )
        projects.max_file_size_mb = PROJECT_MAX_FILE_SIZE_MB_CEILING
    projects.dir = state(str(projects.dir or ProjectsConfig.dir))

    own = Path(projects.dir).resolve()
    media = Path(media_dir).resolve()
    index = Path(index_dir).resolve()
    if own == index or _inside(media, own) or _inside(own, media) or _inside(index, own):
        raise ValueError(
            "projects.dir must be a directory of its own: not the media directory, not the "
            "index directory, and not inside the media directory or a parent of either"
        )
    projects.ephemeral_dir = state(str(projects.ephemeral_dir or ProjectsConfig.ephemeral_dir))
    ephemeral = Path(projects.ephemeral_dir).resolve()
    # Everything in it is deleted at every start: it may hold nothing else Polder keeps. Like
    # projects.dir it may lie in the index directory, whose shard discovery lists only the top.
    if _inside(index, ephemeral) or any(
        _inside(ephemeral, other) or _inside(other, ephemeral) for other in (own, media)
    ):
        raise ValueError(
            "projects.ephemeral_dir must be a directory of its own: not the index directory or "
            "a parent of it, and not inside, or a parent of, the projects or media directory "
            "(it is emptied at every start)"
        )
    return projects


def _check_ephemeral_dir(
    projects: ProjectsConfig,
    uploads: UploadsConfig,
    roots: list[SourceRootConfig],
    *,
    database_path: str,
    log_dirs: list[Path],
    data_roots: list[Path],
) -> None:
    """``projects.ephemeral_dir`` must hold nothing else Polder or the user keeps.

    It is emptied at every start, so it must neither lie in nor contain ``uploads.dir``, a
    source root or a log directory, must not contain ``storage.database_path``, and must not be
    or contain a data directory root (``POLDER_DATA_DIR``, the agent's state directory). The
    scan must never index an incognito session's files either.
    """
    ephemeral = Path(projects.ephemeral_dir).resolve()
    uploads_dir = Path(uploads.dir).resolve()
    if _inside(ephemeral, uploads_dir) or _inside(uploads_dir, ephemeral):
        raise ValueError("projects.ephemeral_dir must not lie inside, or contain, uploads.dir")
    if _inside(Path(database_path).resolve(), ephemeral):
        raise ValueError("projects.ephemeral_dir must not contain storage.database_path")
    for log_dir in log_dirs:
        resolved = log_dir.resolve()
        if _inside(ephemeral, resolved) or _inside(resolved, ephemeral):
            raise ValueError(
                "projects.ephemeral_dir must not lie inside, or contain, a log directory"
            )
    for data_root in data_roots:
        if _inside(data_root.resolve(), ephemeral):
            raise ValueError(
                "projects.ephemeral_dir must not be, or contain, the data directory root"
            )
    for position, root in enumerate(roots, start=1):
        if not (root.enabled and root.path):
            continue
        root_path = Path(root.path).resolve()
        if _inside(ephemeral, root_path) or _inside(root_path, ephemeral):
            raise ValueError(
                f"projects.ephemeral_dir must not lie inside, or contain, the source root "
                f"{root.key or f'root-{position}'}: move it out of the indexed folders"
            )


def _build_question_filters(data: Any) -> QuestionFiltersConfig:
    """Validate ``search.question_filters``: ``enabled`` is true or false."""
    filters = _build_dataclass(QuestionFiltersConfig, data)
    if not isinstance(filters.enabled, bool):
        raise ValueError("search.question_filters.enabled must be true or false")
    return filters


def _build_embeddings(data: Any) -> EmbeddingsConfig:
    """Validate ``embeddings``: ``chunk_context`` is true or false."""
    embeddings: EmbeddingsConfig = _build_dataclass(EmbeddingsConfig, data)
    if not isinstance(embeddings.chunk_context, bool):
        raise ValueError("embeddings.chunk_context must be true or false")
    return embeddings


def _build_neighbors(data: Any) -> NeighborsConfig:
    """Validate ``search.neighbors``: ``window`` and ``max_extra_chars`` are 0 or more."""
    neighbors = _build_dataclass(NeighborsConfig, data)
    for name in ("window", "max_extra_chars"):
        value = getattr(neighbors, name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"search.neighbors.{name} must be a whole number of 0 or more")
    return neighbors


def _build_hybrid(data: Any) -> HybridSearchConfig:
    """Validate ``search.hybrid`` (:func:`polder_sdk.hybrid_search.validate_hybrid_config`)."""
    return validate_hybrid_config(_build_dataclass(HybridSearchConfig, data))


def _build_domain(data: dict[str, Any]) -> DomainConfig:
    """One taxonomy entry, with ``names`` checked: a language code to one short line of text."""
    # Imported here: it loads httpx, which the other users of this module do not need.
    from polder_sdk.agent_contract import TOPIC_NAME_MAX, is_topic_name

    domain: DomainConfig = _build_dataclass(DomainConfig, data)
    names = {} if domain.names is None else domain.names
    where = f"domains.known: {domain.key}: names"
    if not isinstance(names, dict):
        raise ValueError(f"{where} must map a language code to a name")
    for language, name in names.items():
        # An unquoted `no:` is false in YAML, hence the check on the type.
        if not isinstance(language, str) or not _LANGUAGE_CODE.fullmatch(language):
            raise ValueError(f"{where} has a key that is not a language code such as 'en'")
        if not is_topic_name(name):
            raise ValueError(
                f"{where}.{language} must be one line of 1 to {TOPIC_NAME_MAX} characters"
            )
    domain.names = names
    return domain


def load_config(config_path: str | Path | None = None) -> Settings:
    """Load the configuration, resolving ``${VAR}`` references and the system profile.

    Args:
        config_path: the configuration file. When omitted, the load order in the module
            docstring applies.

    Raises:
        FileNotFoundError: the configuration file or the taxonomy file it names is missing.
        polder_sdk.env.UnresolvedEnvVarError: a required ``${VAR}`` is not set.
        ValueError: the file is not a mapping, the taxonomy is empty or has invalid ``names``,
            ``language`` has no message catalog, or ``server.host`` is not a loopback address.
    """
    path = resolve_config_path(config_path)
    if not path.is_file():
        raise FileNotFoundError(f"Config file not found: {path}")
    base = path.resolve().parent

    with open(path, encoding="utf-8") as f:
        loaded = yaml.safe_load(f) or {}
    if not isinstance(loaded, dict):
        raise ValueError(f"{path}: the top level must be a mapping")

    resolved = resolve_env_refs(loaded)

    # System profile overlay, applied AFTER env resolution so a profile value is
    # never itself subject to ${VAR} substitution. Without POLDER_PROFILE this
    # returns the mapping unchanged.
    raw: dict[str, Any] = apply_overlay(resolved, PROFILE_COMPONENT) or {}

    # Writable state sits next to the config file in a checkout and under POLDER_DATA_DIR
    # otherwise; inputs then resolve against the installed agent directory (module docstring).
    state_dir = paths.agent_index_dir(PROFILE_COMPONENT)
    log_dir = paths.logs_dir(PROFILE_COMPONENT)
    inputs = base if paths.data_dir() is None else agent_dir()

    def state(value: str) -> str:
        return paths.relocate(value, checkout_base=base, target=state_dir, folder="data")

    def log(value: str) -> str:
        return paths.relocate(value, checkout_base=base, target=log_dir, folder="logs")

    sources_data = raw.get("sources", {}) or {}
    roots = [_build_dataclass(SourceRootConfig, r) for r in sources_data.get("roots", []) or []]
    for root in roots:
        # normpath folds the "../.." of a root that points outside the agent directory
        # (the sample corpus) into the path that logs, links and the database show.
        root.path = os.path.normpath(_anchor(root.path, inputs)) if root.path else root.path
    sources = SourcesConfig(
        roots=roots,
        exclude_patterns=sources_data.get("exclude_patterns", []),
        follow_symlinks=sources_data.get("follow_symlinks", False),
        max_file_size_mb=sources_data.get("max_file_size_mb", 100),
    )

    domains_data = raw.get("domains", {}) or {}
    fallback_domain = domains_data.get("fallback_domain", DomainsConfig.fallback_domain)
    known_file = domains_data.get("known_file", "")
    if known_file:
        known_path = Path(_anchor(known_file, inputs))
        with open(known_path, encoding="utf-8") as f:
            known_raw = yaml.safe_load(f) or {}
        known_list = known_raw.get("known", []) if isinstance(known_raw, dict) else []
        if not known_list:
            raise ValueError(
                f"{known_path} has no 'known' domain list (or it is empty): the "
                f"classifier would silently send every file to '{fallback_domain}'"
            )
    else:
        known_list = domains_data.get("known", [])
    domains = DomainsConfig(
        fallback_domain=fallback_domain,
        known_file=known_file,
        known=[_build_domain(d) for d in known_list],
    )

    parsers_data = raw.get("parsers", {}) or {}
    parsers = ParsersConfig(
        extensions={
            ext: _build_extension(ext, cfg)
            for ext, cfg in (parsers_data.get("extensions", {}) or {}).items()
        },
        libreoffice_path=parsers_data.get("libreoffice_path", ""),
        min_file_size_bytes=parsers_data.get("min_file_size_bytes", 128),
        max_concurrent_parse=parsers_data.get("max_concurrent_parse", 1),
        file_timeout_s=_parse_timeout(parsers_data.get("file_timeout_s")),
        file_memory_limit_mb=_parse_memory_limit(parsers_data.get("file_memory_limit_mb")),
        ocr=_build_dataclass(OcrConfig, parsers_data.get("ocr")),
        redaction=_build_dataclass(RedactionConfig, parsers_data.get("redaction")),
    )
    apply_libreoffice_choice(parsers, path)
    apply_ocr_choice(parsers.ocr, parsers_data.get("ocr"), path)

    # The media store is written by pipeline workers and read by the server: two
    # entrypoints that may run with different working directories.
    media = _build_dataclass(MediaConfig, raw.get("media"))
    media.dir = state(media.dir)

    links_data = raw.get("links", {}) or {}
    links = LinksConfig(
        style=links_data.get("style", "file-uri"),
        drive_to_unc=links_data.get("drive_to_unc", {}) or {},
        path_map=links_data.get("path_map", {}) or {},
    )

    search_data = raw.get("search", {}) or {}
    search = SearchConfig(
        recency_boost=_build_dataclass(RecencyBoostConfig, search_data.get("recency_boost")),
        hybrid=_build_hybrid(search_data.get("hybrid")),
        question_filters=_build_question_filters(search_data.get("question_filters")),
        neighbors=_build_neighbors(search_data.get("neighbors")),
    )

    # Anchoring index_dir matters most: a rebuild started from another working
    # directory would otherwise miss the existing shards, re-embed the whole
    # corpus, and write a stray data/ tree wherever the command happened to run.
    embeddings = _build_embeddings(raw.get("embeddings"))
    embeddings.index_dir = state(embeddings.index_dir)

    storage = _build_dataclass(StorageConfig, raw.get("storage"))
    storage.database_path = state(storage.database_path)

    potential_domains = _build_dataclass(PotentialDomainsConfig, raw.get("potential_domains"))
    potential_domains.log_file = log(potential_domains.log_file)
    potential_domains.summary_file = log(potential_domains.summary_file)

    logging_cfg = _build_dataclass(LoggingConfig, raw.get("logging"))
    logging_cfg.file = log(logging_cfg.file)

    server = _build_dataclass(ServerConfig, raw.get("server"))
    server.host = require_loopback(str(server.host), SERVICE_NAME)

    projects = _build_projects(raw.get("projects"), state, media.dir, embeddings.index_dir)
    uploads = _build_uploads(raw.get("uploads"), state, projects.dir, sources.roots)
    _check_ephemeral_dir(
        projects,
        uploads,
        sources.roots,
        database_path=storage.database_path,
        log_dirs=[
            *([Path(logging_cfg.file).parent] if logging_cfg.file else []),
            *([log_dir] if log_dir is not None else []),
        ],
        # The data directory root, the agent's state directory in it, and a checkout's data/.
        data_roots=[
            root for root in (paths.data_dir(), state_dir, base / "data") if root is not None
        ],
    )

    pipeline = _build_dataclass(PipelineConfig, raw.get("pipeline"))
    pipeline.progress_interval_s = float(pipeline.progress_interval_s)
    if not math.isfinite(pipeline.progress_interval_s) or pipeline.progress_interval_s < 0:
        raise ValueError("pipeline.progress_interval_s must be a number of 0 or more")

    return Settings(
        language=_validate_language(raw.get("language")),
        pipeline=pipeline,
        sources=sources,
        domains=domains,
        routing=_build_dataclass(RoutingConfig, raw.get("routing")),
        parsers=parsers,
        media=media,
        classifier=_build_dataclass(ClassifierConfig, raw.get("classifier")),
        potential_domains=potential_domains,
        schedule=_build_dataclass(ScheduleConfig, raw.get("schedule")),
        storage=storage,
        embeddings=embeddings,
        research=_build_dataclass(ResearchConfig, raw.get("research")),
        search=search,
        links=links,
        server=server,
        projects=projects,
        uploads=uploads,
        logging=logging_cfg,
        source_path=str(path.resolve()),
    )
