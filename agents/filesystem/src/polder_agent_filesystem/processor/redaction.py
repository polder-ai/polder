"""Redact secret-shaped values from extracted text, before anything stores it.

Scope, stated plainly so nobody over-trusts this module: it reliably catches
MACHINE-shaped secrets (PEM blocks, JWTs, connection strings, `key: value`
pairs whose key names a credential). It does NOT catch HUMAN-shaped secrets —
"the password for the mainframe is Summer2024" in a Word document has no
structural marker, and a spreadsheet column headed "Password" puts its values
on different lines than the header. Those need EXCLUSION, not redaction; see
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
  where a blanked line would not.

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
    }
    _CACHE[key] = compiled
    return compiled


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

    return text, hits
