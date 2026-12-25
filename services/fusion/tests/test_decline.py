"""Tests for ``polder_fusion.decline``: which uncited answers only say the sources lack something.

Each row is an answer and its question. A wrong entry among the declines costs a needless note; a
wrong one among the others hides an unsourced fact, so most rows are answers that must not match.
"""

from __future__ import annotations

import time

import pytest

from polder_fusion.decline import MAX_DECLINE_LENGTH, is_pure_decline

SALARY = "What is the salary range for a senior engineer?"
LEAVE = "How do I request leave and what is the salary range?"
NL_SALARY = "Wat is de salarisschaal?"
NL_LEAVE = "Hoe vraag ik verlof aan en wat is het salaris?"

DECLINES = [
    # English
    (
        "The sources contain no information about the salary range for a senior engineer.",
        SALARY,
    ),
    ("The sources contain no information about it.", SALARY),
    ("The sources contain no mention of the salary range.", SALARY),
    ("The sources don\u2019t contain an answer to this question.", SALARY),
    ("The sources do not mention a salary range.", SALARY),
    ("The sources do not say leave is paid.", "Is leave paid?"),
    ("The sources do not say how leave is requested.", "How do I request leave?"),
    (
        "The sources contain no information about how to claim an expense as a diagram.",
        "Show how to claim an expense as a diagram.",
    ),
    (
        "Unfortunately, the supplied sources do not provide any information about the bonus and "
        "the salary range.",
        "What are the bonus and the salary range?",
    ),
    ("**No information found in the sources.**", SALARY),
    ("There is no information in the sources about this.", SALARY),
    ("The salary range for a senior engineer is not mentioned in the available documents.", SALARY),
    ("I cannot answer this question based on the provided sources.", SALARY),
    ("I cannot answer this question. The sources do not mention a salary range.", SALARY),
    # Dutch
    ("De bronnen bevatten daar geen informatie over.", NL_SALARY),
    ("De bronnen bevatten hierover geen informatie.", NL_SALARY),
    ("De bronnen geven geen antwoord op deze vraag.", NL_SALARY),
    ("Geen informatie gevonden in de bronnen.", NL_SALARY),
    ("In de bronnen staat niets over thuiswerkvergoeding.", "Wat is de thuiswerkvergoeding?"),
    ("Op basis van deze fragmenten kan ik de vraag niet beantwoorden.", NL_SALARY),
    ("Verlof is niet beschikbaar in de context.", "Is verlof beschikbaar?"),
    (
        "De bronnen bevatten geen informatie over de afsluitdatum van iteratie 9.",
        "Wanneer is iteratie 9 afgesloten?",
    ),
    (
        "Er is geen informatie beschikbaar over de specifieke story points die zijn toegekend aan "
        "PROJW-5.",
        "Welke specifieke story points zijn toegekend aan PROJW-5?",
    ),
    (
        "De gangbare bewaartermijn voor productie-backups wordt niet genoemd in de beschikbare "
        "documenten.",
        "Wat is de gangbare bewaartermijn voor productie-backups?",
    ),
    (
        "De bronnen vermelden niet hoe lang een iteratie duurt.",
        "Welke maximale duur kent een iteratie binnen dit team?",
    ),
    ("De bronnen vermelden niet of verlof vervalt.", "Vervalt verlof?"),
    (
        "De bronnen geven geen informatie over artikel 12a. De vraag over het maximum boetebedrag "
        "kan niet worden beantwoord op basis van de beschikbare documenten.",
        "Wat is het maximum boetebedrag bij overtreding van artikel 12a?",
    ),
    (
        "De bronnen bevatten geen informatie over het boetebedrag bij overtreding van artikel 5.3 "
        "van de Voorbeeldwet.",
        "Wat is het exacte boetebedrag bij overtreding van artikel 5.3 van de Voorbeeldwet?",
    ),
    (
        "De prioriteit van issue PROJY-77 blijft onbeantwoord in de aangeleverde bronnen.",
        "Wat is de prioriteit van issue PROJY-77?",
    ),
    (
        "De duur van een iteratie wordt in de aangeleverde bronnen niet vermeld.",
        "Welke maximale duur kent een iteratie?",
    ),
    (
        "De bronnen gaan niet specifiek in op refactor-commits.",
        "Welke commit-conventie geldt specifiek voor refactor-commits in dit project?",
    ),
]

OTHER_ANSWERS = [
    # A fact next to the decline: in another sentence, after a mark, or joined by a word.
    ("Leave is requested through the service desk.", LEAVE),
    (
        "The sources contain no information about the salary range. Leave is requested through the "
        "service desk.",
        LEAVE,
    ),
    ("Leave is not available in the sources.\n- Ask the service desk", LEAVE),
    ("Usually 40. The sources do not mention a cap.", "What is the cap?"),
    ("No, there is no information in the sources about a cap.", "Is there a cap?"),
    ("The sources contain no information about the salary range (it is 5000).", SALARY),
    ("The sources do not cover contractors: they get no leave.", LEAVE),
    ("The policy does not provide a cap; the allowance is 2 euro a day.", "What is the cap?"),
    (
        "The sources contain no information about the salary range \u2014 leave goes through the "
        "service desk.",
        LEAVE,
    ),
    (
        "The sources contain no information about the salary range - leave goes through the desk.",
        LEAVE,
    ),
    ("The sources contain no information about the salary range HR sets it yearly.", SALARY),
    ("The sources contain X, but not Y.", SALARY),
    (
        "The sources contain information about iteration 14 and iteration 15, but not about "
        "iteration 9.",
        "When was iteration 9 closed?",
    ),
    (
        "The sources contain no information about the salary range, but leave goes through the "
        "service desk.",
        LEAVE,
    ),
    (
        "The sources contain no information about the salary range and leave is requested through "
        "the desk.",
        LEAVE,
    ),
    (
        "The sources contain no information about the salary range and employees get free lunch.",
        LEAVE,
    ),
    (
        "De bronnen bevatten geen informatie over het salaris, maar verlof vraag je aan bij de "
        "servicedesk.",
        NL_LEAVE,
    ),
    (
        "De bronnen bevatten geen informatie over het salaris en verlof vraag je aan bij de "
        "servicedesk.",
        NL_LEAVE,
    ),
    ("De bronnen noemen geen salaris\nVerlof vraag je aan bij de servicedesk", NL_LEAVE),
    # The same, where every word is an echo of the question.
    (
        "The sources contain no information about the salary range and contracts expire.",
        "Do contracts expire and what is the salary range?",
    ),
    (
        "The sources contain no information about the salary range as contracts expire.",
        "Do contracts expire and what is the salary range?",
    ),
    (
        "De bronnen bevatten geen informatie over het salaris nu contracten verlopen.",
        "Verlopen contracten en wat is het salaris?",
    ),
    # A fact first, and the decline as its condition or its remainder.
    (
        "Leave is requested through the desk and the salary range is not mentioned in the sources.",
        LEAVE,
    ),
    ("Leave is free as the salary range is not mentioned in the sources.", LEAVE),
    (
        "A claim is refused if the receipt is not included in the documents.",
        "Can you confirm that a claim is refused if the receipt is missing?",
    ),
    (
        "Leave expires when it is not mentioned in the sources.",
        "Does leave expire when it is not mentioned?",
    ),
    ("Verlof vervalt als dit niet is vermeld in de bronnen.", "Vervalt verlof?"),
    ("Contact HR this is not mentioned in the sources.", "What is the cap?"),
    ("Everything else is not mentioned in the sources.", "What is the cap?"),
    # A reason, a contrast, a remainder, or an exception inside the topic.
    (
        "The sources contain no information about the salary range because HR keeps it secret.",
        SALARY,
    ),
    ("The sources contain no information about the salary range given confidentiality.", SALARY),
    ("The sources contain no information about the salary range which HR sets each year.", SALARY),
    (
        "The sources contain no information about the bonus managers earn each December.",
        "What is the bonus?",
    ),
    ("De bronnen vermelden geen einddatum omdat het contract is opgezegd.", "Wat is de einddatum?"),
    ("De bronnen bevatten geen informatie over het salaris wegens geheimhouding.", NL_LEAVE),
    ("De bronnen vermelden geen informatie over X buiten de termijn.", "Wat is X?"),
    ("The sources do not specify every step.", "What are the steps?"),
    ("The sources do not mention other limits.", "Is there a limit for managers?"),
    ("The sources do not mention just one limit.", "Is there a limit?"),
    ("The sources do not mention exceptions to the mandatory approval.", "Do I need approval?"),
    ("De bronnen vermelden alleen het team.", "Welk team?"),
    ("De bronnen vermelden niet minder dan drie beperkingen.", "Welke beperkingen zijn er?"),
    # An indirect question that answers the question.
    (
        "The sources do not describe how leave is requested through the service desk.",
        "How do I request leave?",
    ),
    ("The sources do not explain why contractors get free lunch.", "Do contractors get lunch?"),
    (
        "De bronnen beschrijven niet hoe verlof via Workday wordt aangevraagd.",
        "Hoe vraag ik verlof aan?",
    ),
    # A figure that is not in the question.
    ("The sources contain no information about the salary range of 5000 euro.", SALARY),
    ("The sources contain no information about the salary range of five thousand euro.", SALARY),
    ("The sources do not mention the forty-euro cap.", "What is the cap?"),
    ("The sources do not mention a cap of \u00bd.", "What is the cap?"),
    ("De bronnen noemen geen termijn van zesentwintig weken.", "Hoeveel weken is de termijn?"),
    ("De bronnen noemen geen termijn van een halfjaar.", "Wat is de termijn?"),
    # The subject is not the sources, or "no" denies something other than information.
    ("The policy contains no cap.", "Is there a cap?"),
    ("The document does not cover contractors.", "Does the travel policy cover contractors?"),
    ("Het reglement bevat geen maximum.", "Is er een maximum?"),
    ("Artikel 5.3 biedt geen uitzondering, dus de termijn is 6 weken.", "Wat is de termijn?"),
    ("The sources contain no cap on travel.", "Is there a cap on travel?"),
    ("The sources do not allow remote work.", "Is remote work allowed?"),
    (
        "De bronnen bevatten geen uitzondering voor managers.",
        "Is er een uitzondering voor managers?",
    ),
    ("Backups are not provided by the sources.", "Are backups provided?"),
    # Facts about information, answers, or documents the question itself asks about.
    ("No information is shared with third parties.", "Is information shared with third parties?"),
    (
        "Er is geen informatie over klanten gedeeld met derden.",
        "Wordt informatie over klanten gedeeld met derden?",
    ),
    ("No information is available to visitors.", "What do visitors see?"),
    ("No information is available on Sundays.", "When is the desk open?"),
    ("There is no information available.", "Which information is available to support?"),
    ("No data found.", "What did the audit find?"),
    ("Er zijn geen gegevens beschikbaar voor partners.", "Wat is beschikbaar voor partners?"),
    ("The sources contain no answers for customers.", "Do customers get answers?"),
    (
        "According to the sources, no information is available about the cause.",
        "What is the cause of the outage?",
    ),
    ("Uw vraag kan niet worden beantwoord.", "Kan mijn vraag in het weekend worden beantwoord?"),
    ("De e-mail blijft onbeantwoord.", "Wat gebeurt er met een e-mail buiten kantooruren?"),
    (
        "Personal details are not included in the documents.",
        "Are personal details included in the documents for the insurer?",
    ),
    (
        "Prijzen zijn niet opgenomen in de documenten.",
        "Staan er prijzen in de aanbestedingsdocumenten?",
    ),
    # No sentence about the sources at all.
    ("```mermaid\ngraph TD\nA-->B\n```", "Show X as a diagram."),
    ("Not mentioned.", SALARY),
    ("", SALARY),
    (" \n", SALARY),
]


@pytest.mark.parametrize(("answer", "question"), DECLINES)
def test_an_answer_that_only_declines_is_a_decline(answer: str, question: str) -> None:
    assert is_pure_decline(answer, question)


@pytest.mark.parametrize(("answer", "question"), OTHER_ANSWERS)
def test_any_other_answer_is_not_a_decline(answer: str, question: str) -> None:
    assert not is_pure_decline(answer, question)


def test_a_figure_counts_only_when_the_question_has_it() -> None:
    answer = "The sources contain no information about iteration 9."
    assert is_pure_decline(answer, "When was iteration 9 closed?")
    assert not is_pure_decline(answer, "When was the iteration closed?")


def test_one_answer_has_one_language() -> None:
    english = "The sources do not mention a cap."
    dutch = "De bronnen bevatten daar geen informatie over."
    assert is_pure_decline(english, "What is the cap?")
    assert is_pure_decline(dutch, "What is the cap?")
    assert not is_pure_decline(f"{english} {dutch}", "What is the cap?")


def test_a_long_answer_or_one_of_many_sentences_is_not_a_decline() -> None:
    sentence = "The sources do not mention a cap."
    assert is_pure_decline(" ".join([sentence] * 3), "What is the cap?")
    assert not is_pure_decline(" ".join([sentence] * 4), "What is the cap?")
    topic = "cap " * (MAX_DECLINE_LENGTH // 4)
    assert not is_pure_decline(f"The sources do not mention a {topic}", "What is the cap?")


def test_the_check_is_fast_on_repetitive_text() -> None:
    texts = [
        "the " * 99,
        "zevenen" * 57,
        "is not mentioned in the sources " * 12,
        "wordt niet vermeld in de bronnen " * 12,
        "geen informatie over x in de bronnen over " * 9,
        "the sources do not mention " + "a-" * 180,
        "the sources contain no information about " + "a " * 170,
    ]
    started = time.perf_counter()
    for text in texts:
        for question in (text, "leave " * 2000):
            is_pure_decline(text[:MAX_DECLINE_LENGTH], question)
    assert time.perf_counter() - started < 1.0
