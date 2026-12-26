"""The two model calls of a calculation: question to request, and figures to sentences.

Both go to ``research.qa_inference_url`` through the shared
:class:`polder_sdk.inference_client.AsyncInferenceClient`, and only on a loopback host: there
is no opt-in for a remote server here. Neither call ever carries document text:

* :func:`parse_request` sends the question only. With ``structured_output`` the
  ``response_format`` is a ``json_schema`` that pins the operations to the contract's enum (the
  pattern of ``classifier.openai_backend``); without it, ``json_object``. Code checks every
  field afterwards: the item must occur in the question and the operations must be known. Code
  reads the periods a question selects by rules (:func:`selection_of`, :mod:`.periods`, #353):
  "in March", "Q3 2026", "the first six periods", "except the first"; the request then carries
  the selection and the service computes over exactly those documents. Periods the rules cannot
  read for sure ("since the 2nd", "the summer", a bare "tot") are refused as
  ``period_unsupported``. Without a selection, code also reads what the question says about the
  periods (:func:`period_scope`): a count of periods, lists or documents that equals the number
  of documents ("over de vier periodes" with four) or "all periods" is every document, whatever
  the model said, unless the question also holds a word that may narrow it ("behalve", "first",
  "Q3", "summer", "periode drie"): then the model's ``period_filter`` stands. A count of weeks
  or months never overrides the model. A count of periods or lists that is not every document is
  a selection, refused even when the model missed it. When the model saw no filter but such a
  narrowing word is there ("except the first", "the latest list", "Q3"; not the "first" and
  "last" of "from the first period to the last", nor a word of the item) and there is more than
  one document, the question is refused as ``period_unsupported`` too, instead of computing over
  every document without saying so (#460). A wrong figure is worse than a refusal. A measure of
  only calculation words ("het gemiddelde") is no measure.
* :func:`explain` sends the request and the computed figures, with placeholders such as
  ``{lowest_document}`` where a figure belongs to a document: the agent never knows a
  document's name, the gateway fills them in. The answer is checked
  (:func:`check_explanation`): every number in it must be one of the figures or a count, read
  in the answer language's notation; braces only as those placeholders; no links or markdown;
  at most ``explain_max_chars``. Anything else, or ``explain: false`` (the default), gives
  None. The gateway always writes the figures itself; a text only follows them.

``chat_template_kwargs: {"enable_thinking": false}`` keeps hybrid-reasoning models from
spending the token budget on thinking. Logs carry no question, item, or figure.
"""

from __future__ import annotations

import functools
import json
import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import pairwise
from typing import Any, Final
from urllib.parse import urlparse

import httpx

from polder_agent_filesystem.config import ProjectsCalculationConfig, ResearchConfig
from polder_agent_filesystem.projects.calculation.compute import OPERATIONS, Outcome
from polder_agent_filesystem.projects.calculation.numbers import COMMA, DOT, find_numbers
from polder_agent_filesystem.projects.calculation.periods import (
    KIND_FIRST,
    KIND_LAST,
    UNRESOLVED,
    PeriodSelection,
    period_selection,
    question_words,
)
from polder_agent_filesystem.projects.calculation.rows import (
    UNIT_PER,
    contains_phrase,
    measure_words,
    normalize,
    words,
)
from polder_agent_filesystem.projects.calculation.vocabulary import (
    ALL_WORDS,
    DOCUMENT_NOUNS,
    MONTH_WORDS,
    NUMBER_WORDS,
    OPERATION_WORDS,
    PERIOD_WORDS,
    STOP_WORDS,
    SYNONYM_GROUPS,
    TIME_NOUNS,
)
from polder_sdk.inference_client import AsyncInferenceClient, InferenceError
from polder_sdk.locale import Catalog, load_catalog
from polder_sdk.net import is_loopback
from polder_sdk.prompt_text import escape_angle_brackets

logger = logging.getLogger("filesystem.projects.calculation.model")

_PACKAGE = "polder_agent_filesystem"
#: Name of the schema in ``response_format``; OpenAI requires one, llama-server ignores it.
SCHEMA_NAME: Final = "calculation_request"
#: The longest item or measure a request may name.
MAX_PHRASE_CHARS: Final = 200
#: Temperature of both calls: the request must be reproducible, the sentences plain.
_TEMPERATURE: Final = 0.0

REFUSAL_REQUEST_UNCLEAR: Final = "request_unclear"
REFUSAL_PERIOD_UNSUPPORTED: Final = "period_unsupported"

#: What a question says about its periods (:func:`period_scope`).
SCOPE_ALL: Final = "all"
SCOPE_SOME: Final = "some"
#: The longest count of documents written in digits ("over de 13 periodes").
_MAX_COUNT_DIGITS: Final = 3
#: A word between a count and its noun that keeps the noun: "13 price lists".
_NOUN_MODIFIERS: Final = frozenset({"price", "prijs"})
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d\d(?!\d)")
#: Words that may narrow "all periods" to some of them ("all periods except the first", "each
#: week in Q3", "alle periodes tot periode drie"). With one in the question, "all" or a matching
#: count does not override the model: a wrong figure is worse than a refusal. Kept here, with
#: :data:`_NOUN_MODIFIERS`, because only :func:`period_scope` reads them.
_RESTRICTING_WORDS: Final = frozenset(
    {
        # en
        "except",
        "excluding",
        "exclude",
        "without",
        "but",
        "only",
        "first",
        "last",
        "latest",
        "previous",
        "past",
        "recent",
        "since",
        "until",
        "till",
        "before",
        "after",
        "between",
        "half",
        "second",
        "third",
        "fourth",
        "fifth",
        "sixth",
        "seventh",
        "eighth",
        "ninth",
        "tenth",
        "eleventh",
        "twelfth",
        "summer",
        "winter",
        "spring",
        "autumn",
        "fall",
        # nl
        "behalve",
        "zonder",
        "uitgezonderd",
        "exclusief",
        "excl",
        "alleen",
        "enkel",
        "eerste",
        "laatste",
        "vorige",
        "afgelopen",
        "sinds",
        "vanaf",
        "tot",
        "voordat",
        "nadat",
        "tussen",
        "helft",
        "halfjaar",
        "tweede",
        "derde",
        "vierde",
        "vijfde",
        "zesde",
        "zevende",
        "achtste",
        "negende",
        "tiende",
        "elfde",
        "twaalfde",
        "zomer",
        "lente",
        "voorjaar",
        "herfst",
        "najaar",
    }
)
#: Quarters and halves ("q3", "h1") and ordinals in digits ("1st", "2nd", "3rd", "4th", "3e",
#: "2de", "8ste"), as whole words.
_RESTRICTING_TOKEN = re.compile(r"q[1-4]|h[12]|\d+(?:st|nd|rd|th|e|de|ste)")
#: Counts that are no ordinal: "the periods both" names no period.
_BOTH: Final = frozenset({"both", "beide"})
#: "From the first period to the last" ("van de eerste periode tot de laatste", "between the
#: first and the last") spans every period, so its "first" and "last" narrow nothing: the
#: words of that phrase, in order, each with whether it may be left out (:func:`_span_end`).
_ARTICLES: Final = frozenset({"the", "de", "het"})
_SPAN_NOUNS: Final = DOCUMENT_NOUNS | TIME_NOUNS | PERIOD_WORDS
_FULL_SPAN: Final[tuple[tuple[frozenset[str], bool], ...]] = (
    (frozenset({"from", "between", "van", "tussen"}), False),
    (_ARTICLES, True),
    (frozenset({"first", "eerste"}), False),
    (_SPAN_NOUNS, True),
    (frozenset({"to", "till", "until", "through", "and", "tot", "naar", "en"}), False),
    (frozenset({"en"}), True),  # "tot en met"
    (frozenset({"met"}), True),
    (_ARTICLES, True),
    (frozenset({"last", "latest", "laatste"}), False),
    (_SPAN_NOUNS, True),
)

#: Characters and strings an explanation may not contain: links, markdown, markup (also as the
#: figures message escapes it).
_FORBIDDEN: Final = ("[", "]", "<", ">", "&lt;", "&gt;", "`", "*", "|", "#", "://", "www.")
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)

#: The JSON schema of the request call.
REQUEST_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "item": {"type": "string", "maxLength": MAX_PHRASE_CHARS},
        "measure": {"type": "string", "maxLength": MAX_PHRASE_CHARS},
        "operations": {
            "type": "array",
            "items": {"type": "string", "enum": list(OPERATIONS)},
            "minItems": 1,
            "maxItems": len(OPERATIONS),
        },
        "period_filter": {"type": "boolean"},
        "clear": {"type": "boolean"},
    },
    "required": ["item", "measure", "operations", "period_filter", "clear"],
    "additionalProperties": False,
}


class ModelUnavailable(Exception):
    """The inference server is not configured, not on loopback, or did not answer."""


@dataclass(frozen=True)
class CalculationRequest:
    """What to compute: the item, its measure (or None), and the operations in order.

    ``selection``: the periods the question limits the calculation to (#353), read by rules
    (:mod:`.periods`); None for every document.
    """

    item: str
    measure: str | None
    operations: tuple[str, ...]
    selection: PeriodSelection | None = field(default=None, compare=False)

    def to_json(self) -> dict[str, Any]:
        return {"item": self.item, "measure": self.measure, "operations": list(self.operations)}


@functools.cache
def catalog(language: str) -> Catalog:
    """The message catalog of ``language`` (English for a key it lacks), loaded once."""
    return load_catalog(_PACKAGE, language)


class _BodyClient(AsyncInferenceClient):
    """The shared async inference client, plus fixed extra fields in every request body."""

    def __init__(self, *args: Any, extra_body: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._extra_body = extra_body

    def _named(self, body: dict[str, Any]) -> dict[str, Any]:
        return {**super()._named(body), **self._extra_body}


def model_url(research: ResearchConfig) -> str | None:
    """``research.qa_inference_url`` when it is an http(s) URL on a loopback host, else None."""
    url = (research.qa_inference_url or "").strip()
    if not url:
        return None
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not is_loopback(parsed.hostname):
        return None
    return url


async def _chat(
    url: str,
    config: ProjectsCalculationConfig,
    messages: list[dict[str, str]],
    *,
    max_tokens: int,
    extra_body: dict[str, Any],
    client: httpx.AsyncClient | None,
) -> str:
    inference = _BodyClient(
        url,
        timeout=config.model_timeout_s,
        client=client,
        extra_body={"chat_template_kwargs": {"enable_thinking": False}, **extra_body},
    )
    try:
        return await inference.chat_completion(
            messages, max_tokens=max_tokens, temperature=_TEMPERATURE
        )
    except (httpx.HTTPError, InferenceError) as exc:
        raise ModelUnavailable(type(exc).__name__) from None
    finally:
        await inference.aclose()


def _json_object(text: str) -> dict[str, Any] | None:
    raw = _FENCE.sub("", text.strip())
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(raw[start : end + 1])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _measure_in_question(measure: str, question: str) -> bool:
    question_words = set(words(question))
    return all(
        w in question_words
        or any(w in group and not group.isdisjoint(question_words) for group in SYNONYM_GROUPS)
        for w in measure_words(measure)
    )


def _count(word: str) -> int | None:
    if word.isdigit() and len(word) <= _MAX_COUNT_DIGITS:
        return int(word)
    return NUMBER_WORDS.get(word)


def _names_a_period(found: list[str], text: str) -> bool:
    """True when the words name a particular period: a year, a month, "period 3", "periode drie"."""
    if _YEAR.search(text) or any(w in MONTH_WORDS for w in found):
        return True
    nouns = DOCUMENT_NOUNS | TIME_NOUNS | PERIOD_WORDS
    return any(
        w in nouns and (nxt.isdigit() or (nxt in NUMBER_WORDS and nxt not in _BOTH))
        for w, nxt in pairwise(found)
    )


def _may_narrow(found: list[str]) -> bool:
    """True when a word may narrow "all periods" to some (:data:`_RESTRICTING_WORDS`)."""
    return any(w in _RESTRICTING_WORDS or _RESTRICTING_TOKEN.fullmatch(w) for w in found)


def _question_words(question: str, item: str) -> tuple[str, list[str]]:
    """``question`` normalized without ``item`` (as whole words), and its words."""
    text = normalize(question)
    needle = normalize(item)
    if needle:  # as whole words: an item "A" leaves "average" alone
        text = re.sub(rf"(?<![^\W_]){re.escape(needle)}(?![^\W_])", " ", text)
    return text, words(text)


def _span_end(found: list[str], start: int) -> int | None:
    """The index after a :data:`_FULL_SPAN` phrase that starts at ``start``; None without one."""
    at = start
    for options, optional in _FULL_SPAN:
        if at < len(found) and found[at] in options:
            at += 1
        elif not optional:
            return None
    return at


def _without_spans(found: list[str]) -> list[str]:
    """``found`` without the :data:`_FULL_SPAN` phrases ("from the first period to the last")."""
    kept: list[str] = []
    at = 0
    while at < len(found):
        end = _span_end(found, at)
        if end is None:
            kept.append(found[at])
            at += 1
        else:
            at = end
    return kept


def may_narrow(question: str, item: str = "") -> bool:
    """True when ``question`` holds a word that may narrow it to some of the periods.

    The words of :func:`_may_narrow` (:data:`_RESTRICTING_WORDS`, "Q3", "2nd"), read as
    :func:`period_scope` reads them: without ``item``, so an item "Last Mile" narrows nothing.
    "From the first period to the last" spans every period and is left out too.
    """
    _text, found = _question_words(question, item)
    return _may_narrow(_without_spans(found))


def _leftover_narrows(left: list[str]) -> bool:
    """True when words a selection did not read still name a period or may narrow it."""
    return _may_narrow(left) or _names_a_period(left, " ".join(left))


def selection_of(question: str, item: str = "") -> PeriodSelection | str | None:
    """The periods ``question`` selects (:func:`.periods.period_selection`), without ``item``.

    None when it names no period; :data:`.periods.UNRESOLVED` when it names periods, or holds
    a word that may narrow them, in a way the rules do not read for sure.
    """
    text, _found = _question_words(question, item)
    found = question_words(text)
    return period_selection(
        _without_spans(found) if found is not None else None,
        leftover_narrows=_leftover_narrows,
    )


def period_scope(question: str, documents: int | None, item: str = "") -> str | None:
    """What ``question`` says about the periods it covers, given ``documents`` documents.

    - :data:`SCOPE_ALL`: it counts as many periods, lists, documents or files as there are
      documents ("over de vier periodes" with four), or speaks of all of them ("all periods",
      "elke periode"); and it names no particular period (a year, a month, "period 3",
      "periode drie") and holds no word that may narrow it ("except", "first", "tot", "Q3",
      "summer": :data:`_RESTRICTING_WORDS`);
    - :data:`SCOPE_SOME`: it counts periods, lists, documents or files, and not as many as
      there are documents ("the first three periods" of thirteen);
    - None: anything else, the model's ``period_filter`` stands. Weeks, months, quarters and
      years never make it every document, counted or not: four weeks may be four documents or
      one, and thirteen four-weekly lists make twelve months.

    ``item`` is left out first, so a name such as "Batch 2024" names no period.
    """
    text, found = _question_words(question, item)
    counts: list[tuple[str, int]] = []
    covers_all = False
    for index, word in enumerate(found):
        if word not in DOCUMENT_NOUNS and word not in TIME_NOUNS:
            continue
        at = index - 1
        if at >= 1 and found[at] in _NOUN_MODIFIERS:  # "13 price lists"
            at -= 1
        before = found[at] if at >= 0 else ""
        count = _count(before)
        if count is not None:
            counts.append((word, count))
        elif word in DOCUMENT_NOUNS and (
            before in ALL_WORDS or (before in STOP_WORDS and at >= 1 and found[at - 1] in ALL_WORDS)
        ):
            covers_all = True  # "all periods", "all the periods", "elke periode"
    if counts and documents is not None:
        if any(n != documents and noun in DOCUMENT_NOUNS for noun, n in counts):
            return SCOPE_SOME
        if any(n != documents for _, n in counts):
            return None
        # As many periods or lists as documents. A count of weeks or months alone is not
        # enough: "de vier weken" of four documents may be one four-weekly list's weeks.
        if any(noun in DOCUMENT_NOUNS for noun, _ in counts):
            covers_all = True
    if covers_all and not _names_a_period(found, text) and not _may_narrow(found):
        return SCOPE_ALL
    return None


def _period_refused(data: dict[str, Any], question: str, documents: int | None, item: str) -> bool:
    """True when a question without a selection the rules read may be about some periods."""
    scope = period_scope(question, documents, item)
    if scope == SCOPE_SOME or (data.get("period_filter") is True and scope != SCOPE_ALL):
        return True
    # The model saw no filter, but the question holds a word that may narrow it ("except the
    # first", "the latest list", "since the 2nd"): over more than one document the result
    # could cover documents the question leaves out, without saying so (#460). Nothing is
    # computed; the gateway's answer names the documents and asks to ask again.
    return scope is None and documents is not None and documents > 1 and may_narrow(question, item)


def validate_request(
    data: dict[str, Any] | None, question: str, documents: int | None = None
) -> CalculationRequest | str:
    """The request in ``data`` (the model's answer), or the refusal code it amounts to.

    ``documents``: how many documents the calculation reads, for :func:`period_scope`.
    """
    if data is None:
        return REFUSAL_REQUEST_UNCLEAR
    item, measure, operations = data.get("item"), data.get("measure"), data.get("operations")
    if data.get("clear") is False:
        return REFUSAL_REQUEST_UNCLEAR
    if not isinstance(item, str) or not isinstance(operations, list):
        return REFUSAL_REQUEST_UNCLEAR
    item = " ".join(item.split())
    if not item or len(item) > MAX_PHRASE_CHARS or not contains_phrase(question, item):
        return REFUSAL_REQUEST_UNCLEAR
    if not operations or not all(isinstance(op, str) and op in OPERATIONS for op in operations):
        return REFUSAL_REQUEST_UNCLEAR
    # A selection the rules read (#353): "in March", "Q3 2026", "the first six periods",
    # "except the first". The service computes over exactly the documents of those periods;
    # the model's period_filter (a yes or no, no periods) has nothing to add.
    selection = selection_of(question, item)
    if selection == UNRESOLVED and (documents is None or documents > 1):
        return REFUSAL_PERIOD_UNSUPPORTED
    if isinstance(selection, PeriodSelection):
        # "The three periods in 2026" of thirteen: a count of periods next to a selection by
        # month or number may not match it, and which three is not said. A position carries
        # its own count ("the first three periods").
        if selection.kind not in (KIND_FIRST, KIND_LAST) and (
            period_scope(question, documents, item) == SCOPE_SOME
        ):
            return REFUSAL_PERIOD_UNSUPPORTED
    elif _period_refused(data, question, documents, item):
        return REFUSAL_PERIOD_UNSUPPORTED
    # A measure the model gave must hold up: dropping it would read whatever single number a
    # row holds, which may be another measure than the one asked for.
    clean_measure: str | None = None
    if measure is not None and not isinstance(measure, str):
        return REFUSAL_REQUEST_UNCLEAR
    if isinstance(measure, str):
        measure = " ".join(measure.split())
        # "het gemiddelde" is the calculation, not a figure: the question named no measure.
        named = measure_words(measure)
        if named and all(w in OPERATION_WORDS for w in named):
            measure = ""
        if measure:
            if (
                len(measure) > MAX_PHRASE_CHARS
                or not measure_words(measure)
                or not _measure_in_question(measure, question)
            ):
                return REFUSAL_REQUEST_UNCLEAR
            clean_measure = measure
    return CalculationRequest(
        item,
        clean_measure,
        tuple(dict.fromkeys(operations)),
        selection if isinstance(selection, PeriodSelection) else None,
    )


async def parse_request(
    question: str,
    research: ResearchConfig,
    config: ProjectsCalculationConfig,
    *,
    documents: int | None = None,
    client: httpx.AsyncClient | None = None,
) -> CalculationRequest | str:
    """Turn ``question`` into a request (one model call, the question only).

    Returns the request or a refusal code (``request_unclear``, ``period_unsupported``).
    ``documents`` is the number of documents the calculation reads (see :func:`period_scope`).

    Raises:
        ModelUnavailable: no loopback model URL, or the server did not answer.
    """
    url = model_url(research)
    if url is None:
        raise ModelUnavailable("no loopback research.qa_inference_url")
    messages = catalog("en")
    response_format: dict[str, Any] = (
        {"type": "json_schema", "json_schema": {"name": SCHEMA_NAME, "schema": REQUEST_SCHEMA}}
        if config.structured_output
        else {"type": "json_object"}
    )
    text = await _chat(
        url,
        config,
        [
            {"role": "system", "content": messages.get("calculation.parse.system_prompt")},
            {
                "role": "user",
                "content": messages.get("calculation.parse.user_message", question=question),
            },
        ],
        max_tokens=config.request_max_tokens,
        extra_body={"response_format": response_format},
        client=client,
    )
    return validate_request(_json_object(text), question, documents)


# --- explanation -----------------------------------------------------------------------------

#: Placeholders the explanation may use for documents; the gateway puts the names in. The
#: agent never knows a document's name (ADR 0017).
PLACEHOLDER_LOWEST: Final = "{lowest_document}"
PLACEHOLDER_HIGHEST: Final = "{highest_document}"
PLACEHOLDER_FIRST: Final = "{first_document}"
PLACEHOLDER_LAST: Final = "{last_document}"


def _placeholders(outcome: Outcome) -> list[str]:
    """The placeholders that stand for a document in ``outcome``'s figures."""
    out: list[str] = []
    for figure in outcome.results:
        if figure.operation == "min":
            out.append(PLACEHOLDER_LOWEST)
        elif figure.operation == "max":
            out.append(PLACEHOLDER_HIGHEST)
        elif figure.operation == "change":
            out += [PLACEHOLDER_FIRST, PLACEHOLDER_LAST]
    return out


def _mark(language: str) -> str:
    return COMMA if language == "nl" else DOT


def allowed_numbers(
    request: CalculationRequest, outcome: Outcome, total: int, language: str
) -> set[Decimal]:
    """Every number an explanation may contain: the figures as shown and exact, and the counts."""
    mark = _mark(language)
    allowed = {Decimal(outcome.used), Decimal(total)}
    for figure in outcome.results:
        allowed.add(abs(figure.value))
        if figure.percent is not None:
            allowed.add(abs(figure.percent))
        for text in (figure.display, figure.percent_display or ""):
            for token in find_numbers(text, mark):
                if token.value is not None:
                    allowed.add(abs(token.value))
    for text in (request.item, request.measure or ""):
        for token in find_numbers(text, None):
            if token.value is not None:
                allowed.add(abs(token.value))
    return allowed


def check_explanation(
    text: str,
    request: CalculationRequest,
    outcome: Outcome,
    total: int,
    language: str,
    max_chars: int,
) -> str | None:
    """``text`` (one line) when it may follow the figures; None when it must be left out.

    Every number in it, read in the notation of ``language`` (``0,214`` in Dutch, ``0.214`` in
    English; a shape that only one notation allows, such as ``0.214`` in Dutch, by that shape),
    must be one of :func:`allowed_numbers`. Braces only as the placeholders of these figures;
    no links, markdown or markup.
    """
    answer = " ".join(text.split())
    if not answer or len(answer) > max_chars:
        return None
    if any(sign in answer.lower() for sign in _FORBIDDEN):
        return None
    bare = answer
    for placeholder in _placeholders(outcome):
        bare = bare.replace(placeholder, " ")
    if "{" in bare or "}" in bare:
        return None
    allowed = allowed_numbers(request, outcome, total, language)
    for token in find_numbers(bare, _mark(language)):
        if token.value is None or abs(token.value) not in allowed:
            return None
    return answer


def _figures_message(
    request: CalculationRequest, outcome: Outcome, total: int, language: str
) -> str:
    messages = catalog(language)
    english = catalog("en")
    lines = [f"{english.get('calculation.explain.item_label')}: {request.item}"]
    if request.measure:
        lines.append(f"{english.get('calculation.explain.measure_label')}: {request.measure}")
    if outcome.currency:
        lines.append(f"{english.get('calculation.explain.currency_label')}: {outcome.currency}")
    if outcome.unit:
        # The labels of this message are English whatever the answer's language (the model
        # reads them, the user does not), so "per" is English too.
        unit = f"per {outcome.unit}" if outcome.unit_kind == UNIT_PER else outcome.unit
        lines.append(f"{english.get('calculation.explain.unit_label')}: {unit}")
    documents = english.get("calculation.explain.documents_value", used=outcome.used, total=total)
    lines.append(f"{english.get('calculation.explain.documents_label')}: {documents}")
    for figure in outcome.results:
        name = messages.get(f"calculation.operation.{figure.operation}")
        line = f"{name}: {figure.display}"
        if figure.operation == "min":
            line += f" ({PLACEHOLDER_LOWEST})"
        elif figure.operation == "max":
            line += f" ({PLACEHOLDER_HIGHEST})"
        elif figure.operation == "change":
            if figure.percent_display is not None:
                line += f" ({figure.percent_display}%)"
            line += " " + english.get(
                "calculation.explain.change_between",
                first=PLACEHOLDER_FIRST,
                last=PLACEHOLDER_LAST,
            )
        lines.append(line)
    return escape_angle_brackets("\n".join(lines))


async def explain(
    request: CalculationRequest,
    outcome: Outcome,
    total: int,
    language: str,
    research: ResearchConfig,
    config: ProjectsCalculationConfig,
    *,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """A short text around the figures, checked (:func:`check_explanation`); None otherwise.

    None (the answer has the figures only) with ``explain: false``, without a model, when the
    model fails, or when its text fails the check. The model sees the item, the measure and the
    computed figures, never document text or names: it refers to a document only with a
    placeholder. Never raises for the model.
    """
    url = model_url(research)
    if not config.explain or url is None or not outcome.results:
        return None
    messages = catalog(language)
    system = " ".join(
        (
            messages.get("calculation.explain.system_prompt"),
            messages.get("calculation.explain.language_instruction"),
        )
    )
    try:
        text = await _chat(
            url,
            config,
            [
                {"role": "system", "content": system},
                {"role": "user", "content": _figures_message(request, outcome, total, language)},
            ],
            max_tokens=config.explain_max_tokens,
            extra_body={},
            client=client,
        )
    except ModelUnavailable as exc:
        logger.info("Calculation explanation: model unavailable (%s), left out", exc)
        return None
    checked = check_explanation(text, request, outcome, total, language, config.explain_max_chars)
    if checked is None:
        logger.info("Calculation explanation: model answer failed the check, left out")
    return checked
