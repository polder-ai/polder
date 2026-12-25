"""Recognize an answer that only says that the sources do not hold what was asked.

The prompt lets the model decline in its own words, so a decline is seldom the catalog's sentence.
Such an answer states nothing a source should back, and gets no "could not be linked to a source"
warning (``FusionResponse.declined``). Any other answer without a citation keeps the warning, so
the check is strict: a missed decline costs a needless note, a wrong one hides an unsourced fact.
In doubt an answer is no decline.

An answer is a decline when it is short and every sentence, from its first word to its last, has
one of the sentence forms below, all in one language. Both languages are always tried: the answer
follows the question, not the prompt. There is no "contains" test, unlike the eval's
``decline_patterns.yaml``, which only judges answers to questions known to be unanswerable.

- The subject is the sources, or answering the question. A document's own name is no subject ("The
  policy contains no cap" is a fact), nor is a single "the document". When the question itself is
  about documents, "the documents contain no prices" may be a fact about those, and does not count.
- "Contain no" needs a word such as "information" after it: "The sources contain no exception for
  managers" is a claim. "Do not mention" may take any object.
- What the sources are silent about must be a topic and nothing more (:func:`_is_topic`): plain
  words, no word that adds a reason, a contrast, or a remainder, and few words the question lacks.

A fact inside a noun phrase ("no information about the free lunch") passes: the sentence as a whole
denies having information.

To add a wording, add a sentence form, and to the table in the tests an answer that has it and one
that states a fact in nearly the same words. Do not relax :func:`_is_topic` for it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import pairwise

#: A longer answer, or one of more sentences, says more than that the sources are silent.
MAX_DECLINE_LENGTH = 400
MAX_SENTENCES = 3
#: Content words a topic may have that the question does not: room for "the closing date of
#: iteration 9" when the question was "When was iteration 9 closed?", not for a statement.
MAX_NEW_WORDS = 1


@dataclass(frozen=True)
class _Grammar:
    """The sentence forms of one language, and the word lists that keep a topic a topic."""

    #: Each matches a whole folded sentence. The ``topic`` groups and ``leading`` (a topic that
    #: opens the sentence) hold what the sources lack.
    forms: tuple[re.Pattern[str], ...]
    #: As ``forms``, for sentences that do not name the sources. They count only when the question
    #: is not about information itself ("Which data is available to partners?").
    sourceless_forms: tuple[re.Pattern[str], ...]
    #: Words for information, as they may stand in a question.
    information: frozenset[str]
    #: Words that add a clause, a reason, an exception, or a remainder. Never part of a topic.
    refused: frozenset[str]
    #: Words that can join a second statement; the whole topic must stand in the question.
    coordinators: frozenset[str]
    #: Words that start a dependent clause; every content word must be in the question.
    joiners: frozenset[str]
    #: Verbs, which make a topic a clause: the same rule as for ``joiners``.
    verbs: frozenset[str]
    #: Question words that open an indirect question ("how long an iteration lasts").
    openers: frozenset[str]
    #: Words that start a noun phrase, and the words they may follow inside a topic.
    determiners: frozenset[str]
    prepositions: frozenset[str]
    #: Function words that need not be in the question.
    fillers: frozenset[str]
    #: Number words; like digits, always looked up in the question.
    numbers: re.Pattern[str]
    #: Endings by which a word may differ from its form in the question.
    endings: frozenset[str]


def _words_of(text: str) -> frozenset[str]:
    return frozenset(text.split())


def _forms(*patterns: str) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(pattern) for pattern in patterns)


def _numbers(stems: str, suffixes: str) -> re.Pattern[str]:
    """Number words and their compounds, such as ``twenty-five`` and ``halfjaar``."""
    return re.compile(rf"(?:{stems})(?:-|and|en|ën|{stems})*(?:{suffixes})?(?:-.+)?")


# A sentence is at most MAX_DECLINE_LENGTH characters and a form has at most two of these, so
# matching stays cheap. Which characters a topic may hold is checked in _is_topic.
_TOPIC = r"(?P<topic>.+?)"
_TOPIC_2 = r"(?P<topic2>.+)"
_LEADING = r"(?P<leading>.+?)"

# --- English -----------------------------------------------------------------------------------

_EN_DETERMINERS = (
    r"(?:(?:supplied|provided|available|given|retrieved|shown|these|the|your|my|our) )*"
)
_EN_SOURCES = (
    rf"{_EN_DETERMINERS}(?:sources|documents|snippets|context)"
    r"(?: (?:provided|supplied|shown|available))?"
)
_EN_ADJECTIVES = r"(?:(?:an|any|relevant|specific|direct|explicit) )*"
_EN_INFORMATION = rf"{_EN_ADJECTIVES}(?:information|details?|data|answers?|mention)"
# "No data of customers", "no information for visitors", and "no answers to customers" can be facts;
# "mention of" and "answer to this question" cannot.
_EN_ABOUT = (
    rf"(?:{_EN_INFORMATION}(?: (?:about|on|regarding) {_TOPIC})?"
    rf"|{_EN_ADJECTIVES}mention of {_TOPIC_2}"
    rf"|{_EN_ADJECTIVES}answers? to (?:this|the|your|that) question)"
)
_EN_IN = rf"in {_EN_SOURCES}"
_EN_LEAD = rf"(?:unfortunately,? |sorry,? |based on {_EN_SOURCES},? )?"
_EN_CANNOT = r"(?:can not|cannot|can't|could not|couldn't|am unable to|are unable to)"

_EN = _Grammar(
    forms=_forms(
        # The sources do not contain (any) information about ...
        rf"{_EN_LEAD}{_EN_SOURCES} (?:do not|does not|don't|doesn't)"
        rf" (?:contain|provide|include|give|offer|have) {_EN_ABOUT}",
        rf"{_EN_LEAD}{_EN_SOURCES} (?:contains?|provides?|includes?|gives?|offers?|have|has)"
        rf" no {_EN_ABOUT}",
        # The sources do not mention ...
        rf"{_EN_LEAD}{_EN_SOURCES} (?:do not|does not|don't|doesn't)"
        r" (?:mention|specify|state|describe|cover|address|say|define|answer|explain|indicate)"
        rf" {_TOPIC}",
        # There is no information (about ...) in the sources (about ...)
        rf"{_EN_LEAD}(?:there is )?no {_EN_INFORMATION}(?: (?:is )?(?:available|found))?"
        rf"(?: (?:about|on|regarding) {_TOPIC})? {_EN_IN}"
        rf"(?: (?:about|on|regarding) {_TOPIC_2})?",
        # ... is not mentioned in the sources
        rf"{_EN_LEAD}{_LEADING} (?:is|are) not"
        r" (?:mentioned|specified|stated|described|covered|defined|given|provided|found|available"
        rf"|included|addressed) {_EN_IN}",
        # I cannot answer this question (based on the sources)
        rf"{_EN_LEAD}(?:i|we) {_EN_CANNOT} answer (?:this|the|your|that) question"
        rf"(?: (?:based on|from|with|using) {_EN_SOURCES})?",
        rf"{_EN_LEAD}(?:this|the|your|that) question (?:can not|cannot|can't) be answered"
        rf" (?:based on|from|with|using|by) {_EN_SOURCES}",
        rf"{_EN_LEAD}this question (?:can not|cannot|can't) be answered",
    ),
    sourceless_forms=_forms(
        # "On" would let in "No information is available on Sundays", and "data" a search result.
        rf"{_EN_LEAD}(?:there is )?no {_EN_ADJECTIVES}information (?:is )?(?:available|found)"
        rf"(?: (?:about|regarding) {_TOPIC})?",
    ),
    information=_words_of("information info data details"),
    refused=_words_of(
        "but however although though while whilst whereas because since so therefore thus hence"
        " only just merely solely simply exclusively except exception exceptions excluding"
        " unless instead rather besides beyond apart aside otherwise yet still despite"
        " notwithstanding nevertheless nonetheless given due owing considering pending until"
        " till once now then even actually meaning indicating implying knowing seeing whereby"
        " case provided assuming supposing whenever wherever also too again additionally"
        " moreover furthermore meanwhile all every each both entire whole full complete other"
        " others another additional further more else remaining rest no not never none nothing"
        " neither"
    ),
    coordinators=_words_of("and or nor plus as"),
    joiners=_words_of("that which who whom whose where when if than via by per after before"),
    verbs=_words_of(
        "is are was were be been has have had do does did can could may might must shall should"
        " will would applies apply gets get receives receive needs need costs cost takes take"
        " requires require lasts last allows allow pays pay"
    ),
    openers=_words_of("how what when where which who whom whose whether why if"),
    determiners=_words_of("a an the this these those it its they i you we my your our"),
    prepositions=_words_of(
        "of for in on to at from with about into without within between under over against during"
    ),
    fillers=_words_of(
        "a an the of for in on to at from with about into any this that these those it its"
        " which who whom whose where when if as than via by per and or nor plus"
        " is was are were be been has have had how what whether why long much many often"
        " i you we my your our exact specific"
    ),
    numbers=_numbers(
        "one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen"
        "|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty"
        "|ninety|hundred|thousand|million|billion|dozen|half|quarter|double|triple|twice"
        "|first|second|third|zero",
        "s|th",
    ),
    endings=_words_of("s es d ed ing"),
)

# --- Dutch -------------------------------------------------------------------------------------

_NL_DETERMINERS = (
    r"(?:(?:de|deze|je|jouw|uw|getoonde|bijgeleverde|meegeleverde|aangeleverde|beschikbare"
    r"|verstrekte|gevonden|gegeven|opgegeven) )*"
)
_NL_SOURCES = rf"{_NL_DETERMINERS}(?:bronnen|documenten|fragmenten|snippets|context)"
_NL_ADJECTIVES = r"(?:(?:relevante|specifieke|directe|expliciete|concrete) )*"
_NL_INFORMATION = rf"{_NL_ADJECTIVES}(?:informatie|gegevens|details|antwoord|vermelding)"
# As in English: not "geen gegevens van klanten" or "geen informatie voor bezoekers".
_NL_ABOUT = (
    rf"(?:{_NL_INFORMATION}(?: (?:over|omtrent) {_TOPIC})?"
    rf"|{_NL_ADJECTIVES}vermelding van {_TOPIC_2}"
    rf"|{_NL_ADJECTIVES}antwoord op (?:deze|de|je|uw) vraag)"
)
_NL_IN = rf"(?:in|uit) {_NL_SOURCES}"
_NL_LEAD = r"(?:helaas,? )?"
_NL_PARTICIPLE = (
    r"(?:vermeld|genoemd|beschreven|gespecificeerd|behandeld|gedefinieerd|aangegeven|gevonden"
    r"|terug te vinden|te vinden|beschikbaar|opgenomen|beantwoord|bekend|te bepalen"
    r"|te beantwoorden)"
)
_NL_AUXILIARY = r"(?:is|zijn|wordt|worden|staat|staan)"
_NL_BASIS = rf"(?:op basis van|aan de hand van|met) {_NL_SOURCES}"

_NL = _Grammar(
    forms=_forms(
        # De bronnen bevatten (hierover) geen informatie (over ...)
        rf"{_NL_LEAD}{_NL_SOURCES} (?:bevat|bevatten|geeft|geven|biedt|bieden|hebben|heeft)"
        rf" (?:(?:hierover|daarover|hiervoor|daarvoor) )?geen {_NL_ABOUT}",
        rf"{_NL_LEAD}{_NL_SOURCES} (?:bevat|bevatten|geeft|geven|biedt|bieden|hebben|heeft)"
        rf" (?:hier|daar) geen {_NL_INFORMATION} over",
        # De bronnen vermelden geen/niet ...
        rf"{_NL_LEAD}{_NL_SOURCES} (?:vermeldt|vermelden|noemt|noemen|specificeert|specificeren"
        rf"|beschrijft|beschrijven) (?:geen|niet) {_TOPIC}",
        rf"{_NL_LEAD}{_NL_SOURCES} (?:gaat|gaan) niet (?:specifiek )?in op {_TOPIC}",
        # Er is geen informatie (over ...) in de bronnen (over ...)
        rf"{_NL_LEAD}(?:er (?:is|zijn|staat) )?geen {_NL_INFORMATION}"
        rf"(?: (?:gevonden|beschikbaar|te vinden))?(?: (?:over|omtrent) {_TOPIC})? {_NL_IN}"
        rf"(?: (?:over|omtrent) {_TOPIC_2})?",
        # ... wordt niet vermeld in de bronnen, in each word order
        rf"{_NL_LEAD}{_LEADING} {_NL_AUXILIARY} niet {_NL_PARTICIPLE} {_NL_IN}",
        rf"{_NL_LEAD}{_LEADING} {_NL_AUXILIARY} {_NL_IN} niet {_NL_PARTICIPLE}",
        rf"{_NL_LEAD}{_LEADING} {_NL_AUXILIARY} niet {_NL_IN} {_NL_PARTICIPLE}",
        rf"{_NL_LEAD}{_LEADING} (?:blijft|blijven) onbeantwoord {_NL_IN}",
        # In de bronnen staat niets over ...
        rf"{_NL_LEAD}in {_NL_SOURCES} (?:staat|is|wordt) (?:niets|geen {_NL_INFORMATION})"
        rf"(?: (?:over|omtrent) {_TOPIC})?(?: (?:gevonden|vermeld|te vinden))?",
        # Ik kan deze vraag niet beantwoorden (op basis van de bronnen)
        rf"{_NL_LEAD}ik kan (?:deze|de|je|uw) vraag niet beantwoorden(?: {_NL_BASIS})?",
        rf"{_NL_LEAD}(?:{_NL_BASIS} )?kan ik (?:deze|de|je|uw) vraag niet beantwoorden"
        rf"(?: {_NL_BASIS})?",
        rf"{_NL_LEAD}(?:deze|de|je|uw) vraag(?: over {_TOPIC})? kan"
        rf" (?:{_NL_BASIS} niet (?:worden beantwoord|beantwoord worden)"
        rf"|niet (?:worden beantwoord|beantwoord worden) {_NL_BASIS})",
        rf"{_NL_LEAD}deze vraag kan niet (?:worden beantwoord|beantwoord worden)",
    ),
    sourceless_forms=_forms(
        rf"{_NL_LEAD}(?:er is )?geen {_NL_ADJECTIVES}informatie"
        rf" (?:gevonden|beschikbaar|te vinden)(?: (?:over|omtrent) {_TOPIC})?",
        rf"{_NL_LEAD}(?:er is )?geen {_NL_ADJECTIVES}informatie (?:over|omtrent) {_TOPIC}"
        r" (?:gevonden|beschikbaar|te vinden)",
    ),
    information=_words_of("informatie info gegevens data details"),
    refused=_words_of(
        "maar echter hoewel ofschoon terwijl omdat doordat aangezien want dus daarom daardoor"
        " daar namelijk immers alleen slechts enkel louter uitsluitend wel behalve uitgezonderd"
        " uitzondering uitzonderingen tenzij mits anders buiten naast toch zodat ondanks"
        " desondanks niettemin wegens vanwege gezien dankzij totdat voordat nadat zodra nu"
        " ingeval geval zolang telkens sinds sedert opdat alvorens teneinde aldus ofwel oftewel"
        " hetgeen trouwens overigens eigenlijk feitelijk gelet gegeven waardoor waarna waarbij"
        " ook tevens bovendien verder nog alle alles elk elke ieder iedere beide hele gehele"
        " volledige complete ander andere anderen overige verdere nadere extra meer rest geen"
        " niet nooit niets niemand noch"
    ),
    coordinators=_words_of("en of plus als zoals"),
    joiners=_words_of(
        "die dat waar waarin waarvan waarop waarmee waarvoor dan door via per wanneer indien na"
    ),
    verbs=_words_of(
        "is zijn was waren wordt worden werd werden heeft hebben had hadden kan kunnen kon mag"
        " mogen moet moeten zal zullen zou geldt gelden krijgt krijgen kost kosten duurt duren"
        " bedraagt bedragen vereist betaalt betalen doet doen kent kennen"
    ),
    openers=_words_of("hoe wat wanneer waar waarin waarom welk welke wie wiens of hoeveel hoelang"),
    determiners=_words_of("een de het deze dit ze hij ik je jij jouw u uw we wij mijn"),
    prepositions=_words_of(
        "van voor in op te aan om uit met bij over naar tot binnen zonder tussen onder tegen"
        " tijdens volgens rond"
    ),
    fillers=_words_of(
        "een de het van voor in op te aan om uit met bij over naar tot deze dit die dat er"
        " waar waarin waarvan waarop waarmee waarvoor als zoals dan door via per wanneer indien"
        " en of plus is zijn was waren wordt worden hoe wat waarom welk welke wie hoeveel hoelang"
        " lang veel vaak ik je jij jouw u uw we wij mijn exacte specifieke precieze"
    ),
    numbers=_numbers(
        "één|eén|eenen|twee|drie|vier|vijf|zes|zeven|acht|negen|tien|elf|twaalf|dertien|veertien"
        "|twintig|dertig|veertig|vijftig|zestig|zeventig|tachtig|negentig|honderd|duizend|miljoen"
        "|miljard|dozijn|half|halve|kwart|dubbele?|driedubbele?|eerste|derde|nul",
        r"de|ste|(?:daag|jaar|jar|uur|uren|wek|maand|maal|voud)\w*",
    ),
    endings=_words_of("s e en n t"),
)

# --- The check ---------------------------------------------------------------------------------

_GRAMMARS = (_EN, _NL)
_SENTENCE_BREAK_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_WORD = r"[^\W_]+(?:(?:[-']|\.(?=[0-9]))[^\W_]+)*"
_WORD_RE = re.compile(_WORD)
#: A word as it may stand in a topic: emphasis and quotes around it are no part of it.
_TOPIC_WORD_RE = re.compile(rf"[*_\"'\u201c\u201d\u2018`]*({_WORD})[*_\"'\u201c\u201d\u2018`]*")
#: The words for the sources, as the question may use them for documents it is about; the first
#: also as the end of a Dutch compound such as "aanbestedingsdocumenten".
_DOCUMENT_ENDINGS = ("document", "documents", "documenten")
_SOURCE_FAMILIES = (
    _words_of("source sources bron bronnen"),
    _words_of("snippet snippets fragment fragments fragmenten"),
    _words_of("context"),
)


def is_pure_decline(answer: str, question: str) -> bool:
    """Whether ``answer`` says only that the sources do not hold what ``question`` asks.

    ``answer`` is the repaired answer. The caller checks that it has no citation and was not cut
    off.
    """
    text = _plain_apostrophes(answer).strip()
    if not text or len(text) > MAX_DECLINE_LENGTH:
        return False
    folded = (
        " ".join(sentence.split()).strip(" *_\"'.!").casefold()
        for sentence in _SENTENCE_BREAK_RE.split(text)
    )
    sentences = [sentence for sentence in folded if sentence]
    if not 0 < len(sentences) <= MAX_SENTENCES:
        return False
    asked = _WORD_RE.findall(_plain_apostrophes(question).casefold())
    return any(
        all(_is_decline_sentence(sentence, grammar, asked) for sentence in sentences)
        for grammar in _GRAMMARS
    )


def _plain_apostrophes(text: str) -> str:
    return text.replace("\u2019", "'")


def _is_decline_sentence(sentence: str, grammar: _Grammar, asked: list[str]) -> bool:
    forms = grammar.forms
    if grammar.information.isdisjoint(asked):
        forms += grammar.sourceless_forms
    for form in forms:
        match = form.fullmatch(sentence)
        if match is None:
            continue
        topics = [name for name, topic in match.groupdict().items() if topic is not None]
        if any(
            not _is_topic(match[name], grammar, asked, leading=name == "leading") for name in topics
        ):
            continue
        around, end = "", 0
        for start, stop in sorted(match.span(name) for name in topics):
            around += sentence[end:start]
            end = stop
        if not _names_asked_sources(around + sentence[end:], asked):
            return True
    return False


def _names_asked_sources(around: str, asked: list[str]) -> bool:
    """Whether ``around``, a sentence without its topics, names the sources as the question does.

    The question may then be about documents of its own, and the sentence a fact about those.
    """
    used = _WORD_RE.findall(around)
    if any(word in _DOCUMENT_ENDINGS for word in used):
        return any(word.endswith(_DOCUMENT_ENDINGS) for word in asked)
    return any(
        not family.isdisjoint(used) and not family.isdisjoint(asked) for family in _SOURCE_FAMILIES
    )


def _is_topic(topic: str, grammar: _Grammar, asked: list[str], *, leading: bool) -> bool:
    """Whether ``topic`` only names what was asked about, and states nothing about it.

    A ``leading`` topic opens the sentence, where the rest can be a mere condition: "A claim is
    refused if the receipt | is not included in the documents". It must therefore be a noun phrase
    or an indirect question, whatever the question says.
    """
    words: list[str] = []
    for token in topic.split():
        bare = _TOPIC_WORD_RE.fullmatch(token)
        if bare is None:  # punctuation, a dash, a currency sign, markup
            return False
        words.append(bare[1])
    if not words or not grammar.refused.isdisjoint(words):
        return False
    known = set(asked)
    for word in words:
        is_number = any(ch.isnumeric() for ch in word) or grammar.numbers.fullmatch(word)
        if is_number and word not in known:
            return False
    indirect_question = words[0] in grammar.openers
    rest = words[1:] if indirect_question else words
    joined = not grammar.joiners.isdisjoint(rest)
    coordinated = not grammar.coordinators.isdisjoint(rest)
    has_verb = not grammar.verbs.isdisjoint(rest)
    if leading and (joined or coordinated or (has_verb and not indirect_question)):
        return False
    if coordinated:
        # "The bonus and contracts expire" can echo the question word for word and still state
        # something; only the same phrase cannot.
        return f" {' '.join(rest)} " in f" {' '.join(asked)} "
    new = {
        word
        for word in words
        if word not in grammar.fillers and not _is_asked(word, grammar, known)
    }
    if indirect_question:
        return new <= grammar.verbs
    if joined or has_verb:
        return not new
    # A second noun phrase right after a noun starts a new clause: "contact HR this is not ...".
    if any(
        word in grammar.determiners and before not in grammar.prepositions | grammar.determiners
        for before, word in pairwise(words)
    ):
        return False
    return len(new) <= MAX_NEW_WORDS


def _is_asked(word: str, grammar: _Grammar, asked: set[str]) -> bool:
    """Whether the question has ``word``, in this form or with another ending."""
    if word in asked:
        return True
    return any(
        (longer.startswith(shorter) and longer[len(shorter) :] in grammar.endings)
        for other in asked
        for shorter, longer in [sorted((word, other), key=len)]
        if len(shorter) >= 4
    )
