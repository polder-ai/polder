"""Recognize an answer that only says that the sources do not hold what was asked.

The prompt lets the model decline in its own words, so a decline is seldom the catalog's sentence.
Such an answer states nothing a source should back, and gets no "could not be linked to a source"
warning (``FusionResponse.declined``). A missed decline costs a needless note, a wrong one hides an
unsourced fact, so only the common wordings count, and in doubt an answer is no decline.

An answer is a decline when it is short and every sentence, from its first word to its last, has
one of the forms below, all in one language. Both languages are always tried: the answer follows
the question, not the prompt. What the sources are silent about must be a topic and nothing more:
see :func:`_is_topic`. A fact inside a noun phrase ("no information about the free lunch") passes:
the sentence as a whole denies having information.

To add a wording, add a form, and to the table in the tests an answer that has it and one that
states a fact in nearly the same words. Do not relax :func:`_is_topic` for it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: A longer answer, or one of more sentences, says more than that the sources are silent.
MAX_DECLINE_LENGTH = 400
MAX_SENTENCES = 3


@dataclass(frozen=True)
class _Grammar:
    """The sentence forms of one language, and the words that make a topic more than a topic."""

    #: Each matches a whole folded sentence. ``topic`` is what the sources lack. ``subject`` is the
    #: stem of the word for the sources (or for information, when the sentence names no sources).
    forms: tuple[re.Pattern[str], ...]
    #: Words that add a reason, a contrast, an exception or a remainder: never in a topic.
    refused: frozenset[str]
    #: Words that can join a second statement: the topic must then stand in the question as it is.
    joining: frozenset[str]
    #: Words of a clause, which can state something: no word may then be new.
    clause: frozenset[str]
    #: Other words that need not be in the question.
    function: frozenset[str]


def _forms(*patterns: str) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(pattern) for pattern in patterns)


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


_TOPIC = r"(?P<topic>.+)"

# "The sources" or "the documents", never a single document: "The policy contains no cap" is a fact.
_EN_SOURCES = (
    r"(?:(?:the|these|your|supplied|provided|available|given|retrieved) )*"
    r"(?P<subject>source|document|snippet|context)(?:s|(?<=context))(?: provided)?"
)
_EN_ADJECTIVES = r"(?:(?:an|any|relevant|specific) )*"
# Without such a word "contain no" is a claim: "The sources contain no exception for managers".
_EN_INFORMATION = rf"{_EN_ADJECTIVES}(?:information|details|data|answer)"
_EN_ABOUT = rf"(?:about|on|regarding) {_TOPIC}"
_EN_NOT = r"(?:do not|does not|don't|doesn't)"
_EN_CANNOT = r"(?:can not|cannot|can't|am unable to)"
_EN_BASIS = rf"(?: (?:based on|from|with|using) {_EN_SOURCES})?"

_EN = _Grammar(
    forms=_forms(
        rf"{_EN_SOURCES} (?:{_EN_NOT} (?:contain|provide|include|have)"
        rf"|(?:contains?|provides?|includes?|have|has) no)"
        rf" {_EN_INFORMATION}(?: {_EN_ABOUT}| to (?:this|the|your) question)?",
        rf"{_EN_SOURCES} {_EN_NOT}"
        rf" (?:mention|specify|state|describe|cover|address|say|explain) {_TOPIC}",
        rf"(?:there is )?no {_EN_INFORMATION}(?: available| found)? in {_EN_SOURCES}"
        rf"(?: {_EN_ABOUT})?",
        rf"(?:there is )?no {_EN_INFORMATION}(?: available| found)? {_EN_ABOUT} in {_EN_SOURCES}",
        rf"(?:there is )?no {_EN_ADJECTIVES}(?P<subject>info)rmation (?:is )?(?:available|found)"
        rf" (?:about|regarding) {_TOPIC}",
        rf"i {_EN_CANNOT} answer (?:this|the|your) question{_EN_BASIS}",
        rf"this question (?:can not|cannot|can't) be answered{_EN_BASIS}",
    ),
    refused=_words(
        "but however although though while whereas because since so therefore thus now unless until"
        " yet besides beyond despite except exception exceptions only just all every each both"
        " other others another more further no not never none nothing"
    ),
    joining=_words("and or nor plus as"),
    clause=_words(
        "is are was were be been has have had do does did can could may might must should will"
        " would how what when where which who whom whose whether why if that than it they he she"
        " you we i"
    ),
    function=_words(
        "a an the this these those any my your our its of for in on to at from with about long much"
        " many often exact specific"
    ),
)

_NL_SOURCES = (
    r"(?:(?:de|deze|je|uw|getoonde|bijgeleverde|meegeleverde|aangeleverde|beschikbare|verstrekte"
    r"|gevonden|gegeven) )*"
    r"(?P<subject>bron|document|fragment|snippet|context)(?:nen|en|s|(?<=context))"
)
_NL_ADJECTIVES = r"(?:(?:relevante|specifieke) )*"
_NL_INFORMATION = rf"{_NL_ADJECTIVES}(?:informatie|gegevens|details|antwoord)"
_NL_ABOUT = rf"over {_TOPIC}"
_NL_BASIS = rf"op basis van {_NL_SOURCES}"

_NL = _Grammar(
    forms=_forms(
        rf"{_NL_SOURCES} (?:bevat|bevatten|geeft|geven|bieden)(?: (?:hier|daar)(?:over)?)? geen"
        rf" {_NL_INFORMATION}(?: over| {_NL_ABOUT}| op (?:deze|de|je|uw) vraag)?",
        rf"{_NL_SOURCES} (?:vermelden|noemen|beschrijven|specificeren) (?:geen|niet) {_TOPIC}",
        rf"{_NL_SOURCES} gaan niet (?:specifiek )?in op {_TOPIC}",
        rf"(?:er is )?geen {_NL_INFORMATION}(?: gevonden| beschikbaar| te vinden)? in {_NL_SOURCES}"
        rf"(?: {_NL_ABOUT})?",
        rf"(?:er is )?geen {_NL_INFORMATION}(?: gevonden| beschikbaar| te vinden)? {_NL_ABOUT}"
        rf" in {_NL_SOURCES}",
        rf"(?:er is )?geen {_NL_ADJECTIVES}(?P<subject>info)rmatie (?:gevonden|beschikbaar)"
        rf" {_NL_ABOUT}",
        rf"in {_NL_SOURCES} (?:staat|is) (?:niets|geen {_NL_INFORMATION})(?: {_NL_ABOUT})?",
        rf"ik kan (?:deze|de|je|uw) vraag niet beantwoorden(?: {_NL_BASIS})?",
        rf"{_NL_BASIS} kan ik (?:deze|de|je|uw) vraag niet beantwoorden",
        rf"deze vraag kan niet (?:worden beantwoord|beantwoord worden)(?: {_NL_BASIS})?",
    ),
    refused=_words(
        "maar echter hoewel terwijl omdat doordat aangezien want dus daarom nu tenzij totdat zodat"
        " toch naast buiten ondanks wegens behalve uitzondering uitzonderingen alleen slechts enkel"
        " wel alle alles elk elke ieder iedere beide ander andere anderen overige verdere meer"
        " geen niet nooit niets"
    ),
    joining=_words("en of plus als zoals"),
    clause=_words(
        "is zijn was waren wordt worden werd heeft hebben had kan kunnen mag mogen moet moeten zal"
        " zullen zou hoe wat wanneer waar waarom welk welke wie of die dat dan ze hij ik je we wij"
    ),
    function=_words(
        "een de het deze dit er mijn jouw uw van voor in op te aan om uit met bij over naar lang"
        " veel vaak hoeveel exacte specifieke"
    ),
)

_SENTENCE_BREAK_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_LEAD_RE = re.compile(r"^(?:unfortunately|sorry|helaas),? ")
_WORD = r"[^\W_]+(?:(?:[-']|\.(?=[0-9]))[^\W_]+)*"
_WORD_RE = re.compile(_WORD)
#: A word as it may stand in a topic: emphasis and quotes around it are no part of it.
_TOPIC_WORD_RE = re.compile(rf"[*_\"'\u201c\u201d\u2018`]*({_WORD})[*_\"'\u201c\u201d\u2018`]*")
#: Endings by which a word may differ from its form in the question.
_ENDINGS = _words("s es d ed ing e en n t")
#: What a figure looks like, in digits or in words. It also hits other words ("tender"); that only
#: keeps a warning.
_NUMBER_RE = re.compile(
    r"\b(?:one|two|six|ten|zes|acht|elf|nul)|three|four|five|seven|eight|nine|eleven|twelve|teen"
    r"|twent|thirt|fort|fift|hundred|thousand|million|dozen|hal[fv]|quarter|double|triple|twice"
    r"|één|twee|drie|vier|vijf|zeven|negen|tien|twaalf|tig|honderd|duizend|miljoen|kwart|dubbel"
)


def is_pure_decline(answer: str, question: str) -> bool:
    """Whether ``answer`` says only that the sources do not hold what ``question`` asks.

    ``answer`` is the repaired answer. The caller checks that it has no citation and was not cut
    off.
    """
    text = answer.replace("\u2019", "'").strip()
    if len(text) > MAX_DECLINE_LENGTH:
        return False
    folded = (
        _LEAD_RE.sub("", " ".join(sentence.split()).strip(" *_\"'.!").casefold())
        for sentence in _SENTENCE_BREAK_RE.split(text)
    )
    sentences = [sentence for sentence in folded if sentence]
    if not 0 < len(sentences) <= MAX_SENTENCES:
        return False
    asked = _WORD_RE.findall(question.replace("\u2019", "'").casefold())
    return any(
        all(_is_decline_sentence(sentence, grammar, asked) for sentence in sentences)
        for grammar in (_EN, _NL)
    )


def _is_decline_sentence(sentence: str, grammar: _Grammar, asked: list[str]) -> bool:
    for form in grammar.forms:
        match = form.fullmatch(sentence)
        if match is None:
            continue
        groups = match.groupdict()
        subject, topic = groups["subject"], groups.get("topic")
        # When the question is itself about documents (or information), "the documents contain no
        # details" may be a fact about those.
        if subject is not None and any(subject in word for word in asked):
            continue
        if topic is None or _is_topic(topic, grammar, asked):
            return True
    return False


def _is_topic(topic: str, grammar: _Grammar, asked: list[str]) -> bool:
    """Whether ``topic`` only names what was asked about, and states nothing about it.

    It holds plain words, none of them refused, and its content words stand in the question. A noun
    phrase may have one that does not, unless that is a figure: "the closing date of iteration 9"
    when the question was "When was iteration 9 closed?".
    """
    words: list[str] = []
    for token in topic.split():
        bare = _TOPIC_WORD_RE.fullmatch(token)
        if bare is None:  # punctuation, a dash, a currency sign, markup
            return False
        words.append(bare[1])
    if not grammar.refused.isdisjoint(words):
        return False
    # The first word joins nothing: Dutch "of" there means "whether".
    if not grammar.joining.isdisjoint(words[1:]):
        # Even an echo word for word can state something: "the bonus and contracts expire".
        return f" {' '.join(words)} " in f" {' '.join(asked)} "
    known = grammar.clause | grammar.function
    new = {word for word in words if word not in known and not _is_asked(word, asked)}
    if not grammar.clause.isdisjoint(words):
        return not new
    return len(new) <= 1 and not any(
        _NUMBER_RE.search(word) or any(ch.isnumeric() for ch in word) for word in new
    )


def _is_asked(word: str, asked: list[str]) -> bool:
    """Whether the question has ``word``, in this form or with another ending."""
    for other in asked:
        shorter, longer = sorted((word, other), key=len)
        if word == other or (
            len(shorter) >= 4 and longer.startswith(shorter) and longer[len(shorter) :] in _ENDINGS
        ):
            return True
    return False
