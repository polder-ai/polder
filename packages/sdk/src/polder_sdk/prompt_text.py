"""Document text in a prompt stays literal.

A model's chat template uses markup such as ``<|im_end|>`` or ``<think>`` as control tokens, and
an inference server reads that markup in the prompt text it receives as those tokens. A document
that contains such text would then change the shape of the conversation.
:func:`escape_angle_brackets` replaces ``<`` and ``>`` in the text of a document, so the markup
stays plain text. Fusion does the same for its snippets; the agents use this helper for document
text, source fields and chat history in their prompts.

Only the angle brackets change. ``&`` stays as it is, so plain-text prompts keep ``R&D``
readable.
"""

from __future__ import annotations


def escape_angle_brackets(text: str) -> str:
    """``text`` with ``<`` as ``&lt;`` and ``>`` as ``&gt;``; everything else is kept."""
    return text.replace("<", "&lt;").replace(">", "&gt;")
