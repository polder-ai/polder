"""Calculations over a project's documents (#319, v1): average, sum, min, max, change.

Extract, compute in code, then explain. A model turns the question into a request (the
question only), code reads one value per document from its extracted text and computes with
``Decimal``; the gateway writes the figures, and with ``explain`` on a model adds a few
sentences after them (from the figures only, checked). No document text ever reaches a model.

Modules:
    vocabulary  English and Dutch words for measures, currencies, units and periods
    numbers     numbers in text as Decimal: separators, currencies, units, display
    rows        find one item's value in one document's text (no model)
    compute     the operations, the refusals, and the display figures
    model       the two model calls and the checks of their answers
    service     one run: slots, time limit, disconnects, the NDJSON events
"""
