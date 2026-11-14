"""The assistant persona: its name, how it is validated, and its default.

The name reaches the system prompt (see :mod:`polder_fusion.prompt`), so it is held to a narrow
alphabet: after NFC normalization, 1 to ``MAX_NAME_LENGTH`` characters, the first a letter or a
digit, the rest letters, digits, spaces, and ``. ' -``. That rules out newlines, control and
format characters (zero-width, bidi overrides), and the markup characters ``<>[]{}`` that could
forge a ``<snippet>`` envelope or a ``[id]`` citation. The API gateway applies the same rule
(apps/api/src/common/assistant.ts); fusion checks again because the name also arrives in the
request (``FusionRequest.persona``).

The configured gender is validated with the rest of the ``assistant`` section but never used
here: it does not go into a prompt.
"""

from __future__ import annotations

import unicodedata
from typing import Literal

#: The name when ``assistant.name`` is not configured.
DEFAULT_ASSISTANT_NAME = "Berta"
AssistantGender = Literal["female", "male", "neutral"]
#: The gender when ``assistant.gender`` is not configured. Never part of a prompt.
DEFAULT_ASSISTANT_GENDER: AssistantGender = "female"
#: Longest name, in code points after NFC normalization.
MAX_NAME_LENGTH = 24
#: Characters allowed after the first one, besides letters and digits.
_INNER_PUNCTUATION = frozenset(" .'-")


def _is_letter_or_digit(char: str) -> bool:
    """``\\p{L}`` or ``\\p{N}``: the Unicode general category starts with L or N."""
    return unicodedata.category(char)[0] in {"L", "N"}


def normalize_assistant_name(value: str) -> str:
    """Return ``value`` NFC-normalized, or raise ValueError when it is not a valid name.

    The rule matches ``^[\\p{L}\\p{N}][\\p{L}\\p{N} .'-]*$`` with 1 to ``MAX_NAME_LENGTH``
    characters.
    """
    name = unicodedata.normalize("NFC", value)
    if not 1 <= len(name) <= MAX_NAME_LENGTH:
        raise ValueError(
            f"assistant name must be 1 to {MAX_NAME_LENGTH} characters, got {len(name)}"
        )
    first, rest = name[0], name[1:]
    if not _is_letter_or_digit(first) or not all(
        _is_letter_or_digit(c) or c in _INNER_PUNCTUATION for c in rest
    ):
        raise ValueError(
            f"assistant name {name!r} must start with a letter or digit and contain only "
            "letters, digits, spaces, and . ' -"
        )
    return name
