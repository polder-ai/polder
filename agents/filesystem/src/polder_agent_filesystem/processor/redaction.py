"""Redact secret-shaped values from extracted text, before anything stores it.

Scope, stated plainly so nobody over-trusts this module: it reliably catches
MACHINE-shaped secrets (PEM blocks, JWTs, connection strings, `key: value`
pairs whose key names a credential). It does NOT catch HUMAN-shaped secrets —
"the password for the mainframe is Summer2024" in a Word document has no
structural marker. Those need EXCLUSION, not redaction; see
sources.exclude_patterns in config.yaml. Redaction is defence in depth for what
we do not know about, never the primary control.

Two tiers, deliberately unequal:

- Tier 1 (key-aware) decides from the KEY ALONE and never inspects the value.
  `password: "hunter2"` and `password: "<long base64 string>"` are treated
  identically because the decision never depended on the value. This tier only
  works where structure survives — i.e. the JSON/XML flattener.
- Tier 2 (value-shape) runs over the final text of EVERY parser at the single
  choke point. It replaces only the captured secret group, so the label
  survives: "Password: ******" stays classifiable and readable in a citation,
  where a blanked line would not. A table column headed "Password" puts its
  values on other lines than its label, out of reach of a pattern: tables are
  read row by row (_redact_columns).

A false positive is worse than it looks: shredding legitimate content across
thousands of files is silent and permanent, and trains readers to ignore the
placeholder. Hence the benign-value allowlist and the weak/strong key split.
"""

import logging
import re

from polder_agent_filesystem.config import RedactionConfig

logger = logging.getLogger("filesystem.redaction")

# Compiled once per process: 8 parse workers x ~20 patterns per file would
# otherwise recompile on every document.
_CACHE: dict[int, dict] = {}

# A "|" that ends a cell, and the line under the header row of a Markdown table.
_CELL_BORDER = re.compile(r"(?<!\\)\|")
_RULE = re.compile(r"\|?[ \t]*:?-[-:| \t]*")
# A cell with one of these holds a value, so a label after it is no column heading.
_NO_HEADING = re.compile(r"[\d:=]")
_YEAR = re.compile(r"(?:19|20)\d\d")
# An amount or a number under a password heading is no password; under a PIN heading only a code is.
_FIGURE = re.compile(r"[-+€$]?\d[\d.,]*")
_PIN = re.compile(r"\d{4,}(?:[ -]\d{2,})*")


def _compiled(cfg: RedactionConfig) -> dict:
    key = id(cfg)
    hit = _CACHE.get(key)
    if hit is not None:
        return hit
    compiled = {
        "strong_key": re.compile(cfg.strong_key_pattern, re.I),
        "weak_key": re.compile(cfg.weak_key_pattern, re.I),
        "numeric_key": re.compile(cfg.numeric_key_pattern, re.I),
        "benign": re.compile(cfg.benign_value_pattern, re.I),
        "secret_value": re.compile(cfg.secret_value_pattern, re.I),
        # re.S so a PEM block's '.*?' crosses the newlines between its
        # BEGIN/END markers; the other patterns exclude newlines explicitly.
        "shapes": [(p, re.compile(p, re.I | re.M | re.S)) for p in cfg.value_shape_patterns],
        "secret_column": _heading_pattern(cfg.secret_column_pattern),
        "pin_column": _heading_pattern(cfg.pin_column_pattern),
        "column_name": re.compile(cfg.column_name_pattern, re.I),
    }
    _CACHE[key] = compiled
    return compiled


def _heading_pattern(label: str) -> re.Pattern[str]:
    """A whole cell that ends in ``label``: "Password", "**Wi-Fi password** (guests)"."""
    return re.compile(
        rf"[^\d:=]{{0,40}}?(?:{label})\*{{0,3}}(?:[ \t]*\([^()]{{1,40}}\))?\*{{0,3}}", re.I
    )


def _looks_benign(value: str, c: dict) -> bool:
    return bool(c["benign"].fullmatch(value.strip()))


def redact_value(key: str, value: str, cfg: RedactionConfig) -> tuple[str, bool]:
    """Tier 1: redact a value based on its KEY. Returns (value, was_redacted).

    The value is never inspected for the strong-key decision — only to spare
    obviously benign placeholders (empty, ${ENV}, booleans, GUIDs) that would
    make the output worse without protecting anything. Under a numeric key
    (a PIN, a door code) an all-digit value of at least ``min_pin_len`` digits
    is the secret itself, so it is redacted rather than spared as benign.
    """
    if not cfg.enabled or not value:
        return value, False
    c = _compiled(cfg)
    k = str(key).lstrip("@#").strip()

    digits = value.strip()
    if c["numeric_key"].search(k) and digits.isdigit() and len(digits) >= cfg.min_pin_len:
        return cfg.placeholder, True

    if c["strong_key"].search(k):
        if _looks_benign(value, c):
            return value, False
        return cfg.placeholder, True

    # Weak keys ('key', 'cert', 'auth', ...) collide with ordinary documentation
    # ('certification', 'author', a product 'Key' column), so they additionally
    # require the VALUE to look like a secret.
    if (
        c["weak_key"].search(k)
        and len(value) >= cfg.min_secret_len
        and c["secret_value"].search(value)
        and not _looks_benign(value, c)
    ):
        return cfg.placeholder, True
    return value, False


def redact_text(text: str, cfg: RedactionConfig) -> tuple[str, int]:
    """Tier 2: redact secret-shaped substrings anywhere in a text.

    Only the named group 'secret' (or 'pin') is replaced when a pattern
    defines one, so the surrounding label stays intact. A 'secret' value must
    reach min_secret_len and must not look benign; a 'pin' value is short and
    all digits by nature, so its pattern alone decides.
    """
    if not cfg.enabled or not text:
        return text, 0
    c = _compiled(cfg)
    hits = 0

    for _pattern, rx in c["shapes"]:
        groups = rx.groupindex or {}
        group = "pin" if "pin" in groups else "secret" if "secret" in groups else None

        def _sub(m: re.Match, _group: str | None = group) -> str:
            nonlocal hits
            if _group is None:
                # Whole-match pattern (PEM block, JWT): replace it entirely.
                hits += 1
                return cfg.placeholder
            value = m.group(_group)
            if not value:
                return m.group(0)
            if _group == "secret" and (len(value) < cfg.min_secret_len or _looks_benign(value, c)):
                return m.group(0)
            hits += 1
            whole = m.group(0)
            offset = m.start()
            start, end = m.span(_group)
            return whole[: start - offset] + cfg.placeholder + whole[end - offset :]

        text = rx.sub(_sub, text)

    text, in_columns = _redact_columns(text, cfg, c)
    return text, hits + in_columns


def _header(cells: list[str], c: dict) -> tuple[dict[int, bool], bool]:
    """The columns of a header row that hold secrets, and whether every cell is a known heading.

    ``{column: whether it holds PINs}``; empty when the row is no header. The label of such a
    column has a heading, or nothing, in the next filled cell, and no figure or colon in the cells
    before it. With nothing on either side it is a label without its value.
    """
    filled = [n for n, cell in enumerate(cells) if cell]
    if len(filled) < 2:
        return {}, False
    pins = {n for n in filled if c["pin_column"].fullmatch(cells[n])}
    labels = pins | {n for n in filled if c["secret_column"].fullmatch(cells[n])}
    headings = labels | {n for n in filled if c["column_name"].match(cells[n])}
    columns: dict[int, bool] = {}
    for place, n in enumerate(filled):
        if n in labels:
            after = filled[place + 1] if place + 1 < len(filled) else None
            year = after is not None and n in pins and _YEAR.fullmatch(cells[after])
            if after is None or after in headings or year:
                columns[n] = n in pins
        elif _NO_HEADING.search(cells[n]):
            break
    return columns, len(headings) == len(filled)


def _redact_columns(text: str, cfg: RedactionConfig, c: dict) -> tuple[str, int]:
    """Hide the values under a password or PIN heading, in every row of the table.

    A table is the lines up to a blank one; a cell of several lines puts lines without "|" in it. A
    header row counts for all rows below it when it is the first row, or when all its cells are
    known headings. Another one ("Category | Password" halfway a form) counts for one row only. A
    row of known headings starts a new part, with columns of its own.
    """
    hits = 0
    lines = text.split("\n")
    columns: dict[int, bool] = {}
    one_row = False
    rows = 0  # above this line, without titles: those fill one cell, or repeat it
    for at, line in enumerate(lines):
        if not line.strip():
            columns, rows = {}, 0
            continue
        if "|" not in line or _RULE.fullmatch(line.strip()):
            continue
        cells = _CELL_BORDER.split(line)
        values = [cell.strip() for cell in cells]
        found, known = _header(values, c)
        is_first = rows == 0
        rows += len(set(filter(None, values))) > 1
        if found != columns and (known or not columns):
            columns, one_row = found, not (known or is_first)
            continue
        for n, is_pin in columns.items():
            value = values[n] if n < len(values) else ""
            if _is_secret_cell(value, is_pin, cfg, c):
                cells[n] = cells[n].replace(value, cfg.placeholder)
                hits += 1
        lines[at] = "|".join(cells)
        if one_row:
            columns = {}
    return "\n".join(lines), hits


def _is_secret_cell(value: str, is_pin: bool, cfg: RedactionConfig, c: dict) -> bool:
    """Whether a cell under a password or PIN heading holds one, not a remark or an amount."""
    if is_pin:
        return _PIN.fullmatch(value) is not None
    return (
        len(value) >= cfg.min_secret_len
        and len(value.split()) == 1
        and value != cfg.placeholder
        and not _FIGURE.fullmatch(value)
        and not c["column_name"].match(value)
        and not _looks_benign(value, c)
    )
