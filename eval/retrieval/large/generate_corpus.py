#!/usr/bin/env python3
"""Large synthetic corpus and question set for the retrieval evaluation (issue #470).

The small sets under ``eval/retrieval/<agent>/`` are a fast regression alarm. This generator
builds the measurement set for retrieval changes: a few hundred documents of one invented
supplier (Kestrelbrook Software, maker of Rotawick) and six invented customers across 2023-2026,
written so that retrieval has to work for its hits:

- invoices, payment reminders, purchase orders, contracts, contract summaries, support tickets,
  account reviews, service reports and price lists that share one template per type;
- invoice numbers, ticket numbers, contract numbers and purchase-order numbers that differ by a
  single digit, amounts that differ by a few euros, the same customer in every year;
- Dutch and English documents (and questions) side by side;
- the same content in two file types (a draft in Markdown next to the final Word file, a price
  list and a service report in JSON next to Markdown or HTML).

Everything is made up: company and person names are invented placeholders, addresses use
``*.example.test``, and no figure refers to anything real.

The corpus itself is not committed. The generator writes it into a folder (by default
``eval/retrieval/large/filesystem/corpus/``, which git ignores) and checks every file against
the committed ``filesystem/manifest.json`` (document ids, types, languages, SHA-256 checksums), so
every machine indexes byte-identical files. ``filesystem/questions.yaml`` comes from the same
model, so its judgments always name documents that exist. The modification time of every file
is set to the date of the document, so date metadata agrees with the text.

Determinism: one seeded ``random.Random``, drawn only through ``random()`` (the one method whose
sequence Python promises to keep across versions); LF line endings and UTF-8; .docx files built
as uncompressed ZIP archives with fixed timestamps. Standard library only, so ``python3`` runs it
without a project environment.

Usage (from the repository root)::

    python3 eval/retrieval/large/generate_corpus.py                     # write and verify
    python3 eval/retrieval/large/generate_corpus.py --out "$EVAL_DIR/large-corpus"
    python3 eval/retrieval/large/generate_corpus.py --check             # committed files current?
    python3 eval/retrieval/large/generate_corpus.py --write-set         # after changing this file

Exit codes: 0 when the output matches the committed manifest (and set), 1 when it does not, 2 when
the output folder holds files that are not part of the corpus.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import random
import re
import sys
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape, quoteattr

SEED = 470
MANIFEST_FORMAT = 1
HERE = Path(__file__).resolve().parent
SET_DIR = HERE / "filesystem"
MANIFEST_PATH = SET_DIR / "manifest.json"
QUESTIONS_PATH = SET_DIR / "questions.yaml"
DEFAULT_OUT = SET_DIR / "corpus"

YEARS = (2023, 2024, 2025, 2026)
VAT_PERCENT = 21
SUPPLIER = "Kestrelbrook Software B.V."
BILLING_MAIL = "billing@kestrelbrook.example.test"
ACCOUNT_MANAGER = "Alex Account"
SUPPORT_LEAD = "Sasha Support"

PLANS = ("Starter", "Team", "Enterprise")
SKUS = {"Starter": "KB-RW-STR", "Team": "KB-RW-TEAM", "Enterprise": "KB-RW-ENT"}
MAX_USERS: dict[str, int | None] = {"Starter": 25, "Team": 250, "Enterprise": None}
#: Cents per user per month, per year and plan.
PRICES = {
    2023: {"Starter": 350, "Team": 625, "Enterprise": 1000},
    2024: {"Starter": 375, "Team": 650, "Enterprise": 1025},
    2025: {"Starter": 390, "Team": 675, "Enterprise": 1060},
    2026: {"Starter": 400, "Team": 700, "Enterprise": 1100},
}
ANNUAL_DISCOUNT = {2023: 10, 2024: 12, 2025: 15, 2026: 15}
TRAINING_DAY_CENTS = {2023: 90000, 2024: 92500, 2025: 95000, 2026: 97500}

MONTHS = {
    "en": (
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    ),
    "nl": (
        "januari", "februari", "maart", "april", "mei", "juni",
        "juli", "augustus", "september", "oktober", "november", "december",
    ),
}  # fmt: skip
ORDINALS = {
    "en": ("first", "second", "third", "fourth"),
    "nl": ("eerste", "tweede", "derde", "vierde"),
}


# --- Deterministic randomness ----------------------------------------------------------------


class Draw:
    """Seeded choices built on ``random()`` only, whose sequence Python keeps stable."""

    def __init__(self, seed: int) -> None:
        self._rng = random.Random(seed)

    def below(self, n: int) -> int:
        """An integer in ``[0, n)``."""
        return min(int(self._rng.random() * n), n - 1)

    def pick[T](self, items: Sequence[T]) -> T:
        """One item of ``items``."""
        return items[self.below(len(items))]

    def shuffled[T](self, items: Sequence[T]) -> list[T]:
        """A Fisher-Yates shuffled copy of ``items``."""
        out = list(items)
        for i in range(len(out) - 1, 0, -1):
            j = self.below(i + 1)
            out[i], out[j] = out[j], out[i]
        return out


# --- Formatting ------------------------------------------------------------------------------


def money(cents: int, lang: str) -> str:
    """``EUR 1,234.50`` in English, ``EUR 1.234,50`` in Dutch."""
    sign = "-" if cents < 0 else ""
    whole, frac = divmod(abs(cents), 100)
    grouped = f"{whole:,}"
    if lang == "nl":
        return f"{sign}EUR {grouped.replace(',', '.')},{frac:02d}"
    return f"{sign}EUR {grouped}.{frac:02d}"


def euros(amount: int, lang: str) -> str:
    """A whole amount: ``EUR 32,500`` or ``EUR 32.500``."""
    grouped = f"{amount:,}"
    return f"EUR {grouped.replace(',', '.') if lang == 'nl' else grouped}"


def hundredths(value: int, lang: str) -> str:
    """``325`` -> ``3.25`` (``3,25`` in Dutch)."""
    text = f"{value // 100}.{value % 100:02d}"
    return text.replace(".", ",") if lang == "nl" else text


def permille_pct(value: int, lang: str) -> str:
    """A discount in tenths of a percent: ``75`` -> ``7.5%``, ``50`` -> ``5%``."""
    text = f"{value // 10}" if value % 10 == 0 else f"{value // 10}.{value % 10}"
    return (text.replace(".", ",") if lang == "nl" else text) + "%"


def day(d: date, lang: str) -> str:
    """``5 July 2023`` or ``5 juli 2023``."""
    return f"{d.day} {MONTHS[lang][d.month - 1]} {d.year}"


def quarter_start(year: int, quarter: int) -> date:
    """First day of a quarter."""
    return date(year, 3 * (quarter - 1) + 1, 1)


def quarter_end(year: int, quarter: int) -> date:
    """Last day of a quarter."""
    nxt = date(year + 1, 1, 1) if quarter == 4 else quarter_start(year, quarter + 1)
    return nxt - timedelta(days=1)


def months_phrase(year: int, quarter: int, lang: str) -> str:
    """``1 July 2023 - 30 September 2023`` (``t/m`` in Dutch)."""
    sep = " t/m " if lang == "nl" else " - "
    return day(quarter_start(year, quarter), lang) + sep + day(quarter_end(year, quarter), lang)


# --- The invented world ----------------------------------------------------------------------


@dataclass(frozen=True)
class Customer:
    """One invented customer of Kestrelbrook."""

    index: int
    slug: str
    name: str
    code: str
    lang: str
    contact: str
    plan: str
    base_users: int
    growth: int
    purpose_en: str
    purpose_nl: str

    @property
    def email(self) -> str:
        """The contact's address under the customer's ``*.example.test`` domain."""
        return self.contact.lower().replace(" ", ".") + f"@{self.slug}.example.test"

    def purpose(self, lang: str) -> str:
        """What the customer uses Rotawick for."""
        return self.purpose_nl if lang == "nl" else self.purpose_en


CUSTOMERS = (
    Customer(
        0, "brackenfold", "Brackenfold Logistics B.V.", "BRF", "nl", "Vera Voorbeeld", "Team",
        112, 2,
        "scheduling drivers and warehouse crews across three depots",
        "het plannen van chauffeurs en magazijnploegen over drie depots",
    ),
    Customer(
        1, "hollowmere", "Hollowmere Care Group", "HLM", "en", "Sam Sample", "Enterprise",
        310, 6,
        "rostering nurses and care staff in four residential homes",
        "het roosteren van verpleegkundigen en zorgmedewerkers in vier woonzorglocaties",
    ),
    Customer(
        2, "duinwijk", "Bakkerij Duinwijk", "DNW", "nl", "Piet Proef", "Starter",
        18, 0,
        "planning the bakers and the shop staff of two branches",
        "het roosteren van de bakkers en het winkelpersoneel van twee filialen",
    ),
    Customer(
        3, "marrowgate", "Marrowgate Engineering Ltd", "MRG", "en", "Eva Example", "Team",
        104, 2,
        "planning field service engineers and on-call rotas",
        "het plannen van servicemonteurs en storingsdiensten",
    ),
    Customer(
        4, "ottervliet", "Stichting Ottervliet", "OTV", "nl", "Fien Fictief", "Enterprise",
        296, 5,
        "rostering support workers in group homes and day centres",
        "het roosteren van begeleiders in woongroepen en dagbesteding",
    ),
    Customer(
        5, "quillfen", "Quillfen Retail", "QLF", "en", "Tom Test", "Team",
        108, 2,
        "shift planning for the staff of eleven shops",
        "de dienstplanning voor het personeel van elf winkels",
    ),
)  # fmt: skip

# Per customer slug: (original, renewal) values.
DISCOUNT_PERMILLE = {
    "brackenfold": (50, 75),
    "hollowmere": (100, 125),
    "duinwijk": (0, 0),
    "marrowgate": (50, 50),
    "ottervliet": (100, 100),
    "quillfen": (50, 75),
}
NOTICE_MONTHS = {
    "brackenfold": (3, 2),
    "hollowmere": (6, 6),
    "duinwijk": (1, 1),
    "marrowgate": (3, 3),
    "ottervliet": (6, 3),
    "quillfen": (2, 3),
}
PAYMENT_DAYS = {
    "brackenfold": (30, 30),
    "hollowmere": (45, 30),
    "duinwijk": (14, 14),
    "marrowgate": (30, 45),
    "ottervliet": (30, 30),
    "quillfen": (30, 30),
}
P1_HOURS = ({"Starter": 8, "Team": 8, "Enterprise": 4}, {"Starter": 8, "Team": 4, "Enterprise": 2})
UPTIME_TARGET = {"Starter": 9950, "Team": 9970, "Enterprise": 9990}
TRAINING_INCLUDED = {"Starter": 1, "Team": 3, "Enterprise": 5}
#: Invoices that got a payment reminder: (customer slug, quarter index 0..15).
LATE = (
    ("brackenfold", 9),
    ("duinwijk", 3),
    ("duinwijk", 6),
    ("duinwijk", 13),
    ("marrowgate", 2),
    ("marrowgate", 14),
    ("quillfen", 5),
    ("quillfen", 10),
)

#: Error code -> (meaning en, meaning nl, plain words en, plain words nl, priority).
ERRORS: dict[str, tuple[str, str, str, str, str]] = {
    "RW-4417": (
        "a shift overlaps an approved leave request",
        "een dienst overlapt met goedgekeurd verlof",
        "a planned shift clashed with leave that was already approved",
        "een geplande dienst botste met verlof dat al was goedgekeurd",
        "P2",
    ),
    "RW-4471": (
        "a shift exceeds the maximum weekly working hours",
        "een dienst overschrijdt de maximale arbeidsduur per week",
        "a shift went over the limit of hours someone may work in a week",
        "een dienst boven de grens kwam van het aantal uren dat iemand per week mag werken",
        "P2",
    ),
    "RW-4714": (
        "a recurring shift template has no end date",
        "een terugkerend dienstsjabloon heeft geen einddatum",
        "a repeating shift pattern had been set up without ever ending",
        "een herhalend dienstpatroon was ingesteld zonder dat het ooit stopte",
        "P3",
    ),
    "RW-5230": (
        "the calendar sync token has expired",
        "het synchronisatietoken van de agenda is verlopen",
        "the link with the team calendars stopped working after a while",
        "de koppeling met de teamagenda's na een tijd niet meer werkte",
        "P2",
    ),
    "RW-5203": (
        "calendar sync conflicts with an external appointment",
        "agendasynchronisatie botst met een externe afspraak",
        "appointments from another calendar stopped the roster from being published",
        "afspraken uit een andere agenda het publiceren van het rooster tegenhielden",
        "P3",
    ),
    "RW-5320": (
        "the payroll export was rejected because of an unknown cost centre",
        "de salarisexport is geweigerd door een onbekende kostenplaats",
        "the export to the salary administration was refused",
        "de export naar de salarisadministratie werd geweigerd",
        "P1",
    ),
    "RW-6102": (
        "single sign-on refused the login because of clock skew",
        "single sign-on weigerde de login door klokafwijking",
        "logging in with the company account failed because two clocks disagreed",
        "inloggen met het bedrijfsaccount mislukte omdat twee klokken niet gelijk liepen",
        "P1",
    ),
    "RW-6120": (
        "a single sign-on user has not been provisioned",
        "een single-sign-on-gebruiker is niet aangemaakt",
        "new employees could not log in with their company account",
        "nieuwe medewerkers niet konden inloggen met hun bedrijfsaccount",
        "P2",
    ),
}
TEAMS = {
    "en": ("night shift", "warehouse", "field service", "weekend", "kitchen", "reception"),
    "nl": ("nachtdienst", "magazijn", "buitendienst", "weekend", "keuken", "receptie"),
}
TOPICS = {
    "en": ("planning rules", "the payroll export", "the shift-swap module", "the mobile app"),
    "nl": ("planningsregels", "de salarisexport", "de ruildienstenmodule", "de mobiele app"),
}


@dataclass(frozen=True)
class Contract:
    """One two-year subscription agreement (term 0: 2023-2024, term 1: the 2025 renewal)."""

    customer: Customer
    term: int
    number: str
    start: date
    end: date
    discount_permille: int
    notice_months: int
    p1_hours: int
    uptime_target: int
    indexation_cap: int
    liability_cap: int
    payment_days: int
    training_days: int

    @property
    def doc_id(self) -> str:
        return f"contracts/{self.customer.slug}/{self.number}.docx"

    @property
    def summary_id(self) -> str:
        return f"contracts/{self.customer.slug}/{self.number}-summary.md"

    @property
    def renewal(self) -> bool:
        return self.term == 1

    def indexation_anchor(self) -> str:
        """The phrase of the indexation article that only this contract has."""
        if self.customer.lang == "nl":
            return (
                "jaarlijkse indexering is gemaximeerd op "
                f"{hundredths(self.indexation_cap, 'nl')} procent"
            )
        return f"annual indexation is capped at {hundredths(self.indexation_cap, 'en')} percent"

    def liability_anchor(self) -> str:
        """The phrase of the liability article that only this contract has."""
        if self.customer.lang == "nl":
            return f"beperkt tot {euros(self.liability_cap, 'nl')} per contractjaar"
        return f"limited to {euros(self.liability_cap, 'en')} per contract year"


@dataclass(frozen=True)
class Invoice:
    """One quarterly invoice."""

    customer: Customer
    year: int
    quarter: int
    number: str
    issued: date
    due: date
    users: int
    unit_cents: int
    subtotal: int
    discount: int
    extras: tuple[tuple[str, str, int], ...]
    net: int
    vat: int
    total: int
    po: str
    contract: Contract
    ext: str

    @property
    def doc_id(self) -> str:
        return f"invoices/{self.customer.slug}/{self.number}.{self.ext}"

    @property
    def reminder_id(self) -> str:
        return f"invoices/{self.customer.slug}/reminder-{self.number}.md"


@dataclass(frozen=True)
class PurchaseOrder:
    """The customer's yearly purchase order for the subscription."""

    customer: Customer
    year: int
    number: str
    issued: date
    cost_centre: str
    max_euros: int
    users: int

    @property
    def doc_id(self) -> str:
        return f"purchase-orders/{self.customer.slug}/{self.number}.xml"


@dataclass(frozen=True)
class Ticket:
    """One support ticket."""

    customer: Customer
    year: int
    slot: int
    number: str
    code: str
    opened: date
    closed: date
    team: int
    detail: int
    ext: str

    @property
    def doc_id(self) -> str:
        return f"support/{self.customer.slug}/{self.number}.{self.ext}"


@dataclass(frozen=True)
class Review:
    """One half-yearly account review."""

    customer: Customer
    year: int
    half: int
    held: date
    users: int
    training_days: int
    draft_training_days: int
    topic: int
    decision: int
    fillers: tuple[int, ...]
    score: int
    credit: int
    workshop: date
    final_docx: bool

    @property
    def doc_id(self) -> str:
        ext = "docx" if self.final_docx else "md"
        return f"reviews/{self.customer.slug}/{self.held.isoformat()}-account-review.{ext}"

    @property
    def draft_id(self) -> str:
        return f"reviews/{self.customer.slug}/{self.held.isoformat()}-account-review-draft.md"

    def credit_anchor(self) -> str:
        if self.customer.lang == "nl":
            return f"eenmalige servicecredit van {euros(self.credit, 'nl')}"
        return f"one-off service credit of {euros(self.credit, 'en')}"

    def workshop_anchor(self) -> str:
        if self.customer.lang == "nl":
            return f"planningsworkshop op {day(self.workshop, 'nl')}"
        return f"planning workshop on {day(self.workshop, 'en')}"


@dataclass(frozen=True)
class ServiceReport:
    """The quarterly availability and support report."""

    year: int
    quarter: int
    uptime: int
    p1_incidents: int
    maintenance_windows: int
    tickets: tuple[int, ...]
    response_tenths: tuple[int, ...]

    @property
    def html_id(self) -> str:
        return f"reports/service-report-{self.year}-q{self.quarter}.html"

    @property
    def json_id(self) -> str | None:
        if self.year < 2025:
            return None
        return f"reports/service-report-{self.year}-q{self.quarter}.json"


@dataclass
class World:
    """Every entity of the corpus, before rendering."""

    contracts: dict[tuple[int, int], Contract] = field(default_factory=dict)
    invoices: dict[tuple[int, int], Invoice] = field(default_factory=dict)
    orders: dict[tuple[int, int], PurchaseOrder] = field(default_factory=dict)
    tickets: list[Ticket] = field(default_factory=list)
    reviews: dict[tuple[int, int, int], Review] = field(default_factory=dict)
    reports: dict[tuple[int, int], ServiceReport] = field(default_factory=dict)
    late: set[tuple[int, int]] = field(default_factory=set)

    def contract_for(self, customer: Customer, year: int) -> Contract:
        return self.contracts[(customer.index, 0 if year <= 2024 else 1)]


def users_in(customer: Customer, qi: int) -> int:
    """Users invoiced in quarter index ``qi`` (0 = Q1 2023)."""
    return (
        customer.base_users + (customer.growth * qi) // 2 + ((qi * 7 + customer.index * 3) % 5) - 2
    )


def build_world(seed: int = SEED) -> World:
    """The whole invented world, drawn in a fixed order from one seed."""
    draw = Draw(seed)
    world = World()
    slugs = {c.slug: c for c in CUSTOMERS}
    world.late = {(slugs[s].index, qi) for s, qi in LATE}

    for c in CUSTOMERS:
        for term in (0, 1):
            k = c.index * 2 + term
            world.contracts[(c.index, term)] = Contract(
                customer=c,
                term=term,
                number=f"KB-C-{2023 + 2 * term}-{c.index + 1:02d}",
                start=date(2023 + 2 * term, 1, 1),
                end=date(2024 + 2 * term, 12, 31),
                discount_permille=DISCOUNT_PERMILLE[c.slug][term],
                notice_months=NOTICE_MONTHS[c.slug][term],
                p1_hours=P1_HOURS[term][c.plan],
                uptime_target=UPTIME_TARGET[c.plan],
                indexation_cap=200 + 25 * k,
                liability_cap=20000 + 2500 * k,
                payment_days=PAYMENT_DAYS[c.slug][term],
                training_days=TRAINING_INCLUDED[c.plan] + term,
            )

    # Reviews first: the training days agreed in a first-half review are invoiced in Q3.
    for c in CUSTOMERS:
        for yi, year in enumerate(YEARS):
            for half in (1, 2):
                held = (
                    date(year, 6, 10 + 2 * c.index)
                    if half == 1
                    else date(year, 12, 8 + 2 * c.index)
                )
                training = 1 + draw.below(4)
                draft = training + 1 if training < 3 else training - 1
                fillers = tuple(draw.shuffled(range(len(FILLERS["en"])))[:4])
                world.reviews[(c.index, year, half)] = Review(
                    customer=c,
                    year=year,
                    half=half,
                    held=held,
                    users=users_in(c, yi * 4 + (1 if half == 1 else 3)),
                    training_days=training,
                    draft_training_days=draft,
                    topic=draw.below(len(TOPICS["en"])),
                    decision=draw.below(len(DECISIONS["en"])),
                    fillers=fillers,
                    score=6 + draw.below(4),
                    credit=380 + 45 * (c.index * 4 + yi),
                    workshop=date(year + 1, 1, 5 + 4 * c.index + yi),
                    final_docx=half == 1 and year >= 2025,
                )

    for c in CUSTOMERS:
        for yi, year in enumerate(YEARS):
            contract = world.contract_for(c, year)
            nets = []
            po = f"PO-{c.code}-{year}-{17 + 2 * c.index:03d}"
            for q in (1, 2, 3, 4):
                qi = yi * 4 + q - 1
                users = users_in(c, qi)
                unit = PRICES[year][c.plan]
                subtotal = users * unit * 3
                discount = (subtotal * contract.discount_permille + 500) // 1000
                extras: list[tuple[str, str, int]] = []
                if qi == 0:
                    fee = 150000 + 25000 * c.index
                    extras.append(
                        ("Implementation and onboarding", "Implementatie en onboarding", fee)
                    )
                if qi == 8 and c.plan == "Enterprise":
                    extras.append(("Migration to Rotawick 5", "Migratie naar Rotawick 5", 240000))
                if q == 3:
                    review = world.reviews[(c.index, year, 1)]
                    n = review.training_days
                    extras.append(
                        (
                            f"Extra training, {n} day{'s' if n > 1 else ''}",
                            f"Extra training, {n} dag{'en' if n > 1 else ''}",
                            n * TRAINING_DAY_CENTS[year],
                        )
                    )
                net = subtotal - discount + sum(e[2] for e in extras)
                vat = (net * VAT_PERCENT + 50) // 100
                issued = date(year, 3 * (q - 1) + 1, 2 + c.index)
                world.invoices[(c.index, qi)] = Invoice(
                    customer=c,
                    year=year,
                    quarter=q,
                    number=f"INV-{10400 + qi * 10 + c.index + 1}",
                    issued=issued,
                    due=issued + timedelta(days=contract.payment_days),
                    users=users,
                    unit_cents=unit,
                    subtotal=subtotal,
                    discount=discount,
                    extras=tuple(extras),
                    net=net,
                    vat=vat,
                    total=net + vat,
                    po=po,
                    contract=contract,
                    ext="docx" if c.index in (0, 1, 4) else "txt",
                )
                nets.append(subtotal - discount)
            world.orders[(c.index, year)] = PurchaseOrder(
                customer=c,
                year=year,
                number=po,
                issued=date(year - 1, 12, 8 + c.index),
                cost_centre=f"CC-{4400 + 10 * c.index + yi}",
                max_euros=(sum(nets) // 100 // 1000 + 2) * 1000,
                users=users_in(c, yi * 4) + 10,
            )

    sequence = 2301
    for yi, year in enumerate(YEARS):
        codes = {c.index: draw.shuffled(sorted(ERRORS))[:3] for c in CUSTOMERS}
        for slot in (0, 1, 2):
            for c in CUSTOMERS:
                month = (2, 6, 10)[slot] + draw.below(2)
                opened = date(year, month, 3 + 4 * c.index + draw.below(3))
                world.tickets.append(
                    Ticket(
                        customer=c,
                        year=year,
                        slot=slot,
                        number=f"SUP-{sequence}",
                        code=codes[c.index][slot],
                        opened=opened,
                        closed=opened + timedelta(days=1 + draw.below(8)),
                        team=draw.below(len(TEAMS["en"])),
                        detail=draw.below(1000),
                        ext=("txt", "md", "html")[(c.index + slot + yi) % 3],
                    )
                )
                sequence += 1

    uptimes = draw.shuffled(range(9971, 9999))
    for yi, year in enumerate(YEARS):
        for q in (1, 2, 3, 4):
            tickets = tuple(
                sum(
                    1
                    for t in world.tickets
                    if t.customer.index == c.index
                    and quarter_start(year, q) <= t.opened <= quarter_end(year, q)
                )
                for c in CUSTOMERS
            )
            world.reports[(year, q)] = ServiceReport(
                year=year,
                quarter=q,
                uptime=uptimes[yi * 4 + q - 1],
                p1_incidents=draw.below(4),
                maintenance_windows=1 + draw.below(4),
                tickets=tickets,
                response_tenths=tuple(10 + draw.below(51) for _ in CUSTOMERS),
            )
    return world


# --- Documents -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Doc:
    """One corpus file: its id (path below the corpus root), metadata, text and bytes.

    ``text`` is what the filesystem agent extracts: the file itself for text formats, the
    paragraphs joined by blank lines for .docx.
    """

    id: str
    type: str
    lang: str
    day: date
    text: str
    data: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


def text_doc(doc_id: str, kind: str, lang: str, when: date, text: str) -> Doc:
    """A text file: UTF-8, LF line endings, one final newline."""
    body = text.rstrip("\n") + "\n"
    return Doc(doc_id, kind, lang, when, body, body.encode("utf-8"))


_ZIP_TIME = (1980, 1, 1, 0, 0, 0)
_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" '
    'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" ContentType="application/'
    'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    "</Types>"
)
_PACKAGE_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
    'relationships/officeDocument" Target="word/document.xml"/>'
    "</Relationships>"
)
_DOCUMENT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>'
)


def docx_bytes(paragraphs: Sequence[str]) -> bytes:
    """A minimal Word document: one run per paragraph, stored (not deflated) with fixed times.

    Deflate output depends on the zlib build, and ``ZipInfo`` records the host system, so both
    are pinned: the bytes are the same on macOS, Linux and Windows.
    """
    body = "".join(
        f'<w:p><w:r><w:t xml:space="preserve">{escape(p)}</w:t></w:r></w:p>' for p in paragraphs
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}<w:sectPr/></w:body></w:document>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for name, content in (
            ("[Content_Types].xml", _CONTENT_TYPES),
            ("_rels/.rels", _PACKAGE_RELS),
            ("word/document.xml", document),
            ("word/_rels/document.xml.rels", _DOCUMENT_RELS),
        ):
            info = zipfile.ZipInfo(name, date_time=_ZIP_TIME)
            info.create_system = 3
            info.external_attr = 0o644 << 16
            info.compress_type = zipfile.ZIP_STORED
            archive.writestr(info, content.encode("utf-8"))
    return buffer.getvalue()


def docx_doc(doc_id: str, kind: str, lang: str, when: date, paragraphs: Sequence[str]) -> Doc:
    """A .docx file; its text is the paragraphs joined by blank lines, as the agent reads it."""
    paras = [p for p in paragraphs if p]
    return Doc(doc_id, kind, lang, when, "\n\n".join(paras), docx_bytes(paras))


def render_invoice(inv: Invoice) -> Doc:
    c, lang = inv.customer, inv.customer.lang
    contract = inv.contract
    plan_line = (
        f"Rotawick {c.plan}-abonnement, {inv.users} gebruikers x 3 maanden x "
        f"{money(inv.unit_cents, 'nl')}: {money(inv.subtotal, 'nl')}"
        if lang == "nl"
        else f"Rotawick {c.plan} subscription, {inv.users} users x 3 months x "
        f"{money(inv.unit_cents, 'en')}: {money(inv.subtotal, 'en')}"
    )
    lines = [SUPPLIER, "FACTUUR" if lang == "nl" else "INVOICE", ""]
    if lang == "nl":
        lines += [
            f"Factuurnummer: {inv.number}",
            f"Factuurdatum: {day(inv.issued, 'nl')}",
            f"Vervaldatum: {day(inv.due, 'nl')}",
            f"Klant: {c.name}",
            f"T.a.v.: {c.contact} <{c.email}>",
            f"Contract: {contract.number}",
            f"Inkoopordernummer: {inv.po}",
            f"Periode: Q{inv.quarter} {inv.year} ({months_phrase(inv.year, inv.quarter, 'nl')})",
            "",
            plan_line,
        ]
        if inv.discount:
            lines.append(
                f"Contractkorting {permille_pct(contract.discount_permille, 'nl')}: "
                f"{money(-inv.discount, 'nl')}"
            )
        lines += [f"{nl}: {money(cents, 'nl')}" for _, nl, cents in inv.extras]
        lines += [
            "",
            f"Subtotaal excl. btw: {money(inv.net, 'nl')}",
            f"Btw {VAT_PERCENT}%: {money(inv.vat, 'nl')}",
            f"Totaal incl. btw: {money(inv.total, 'nl')}",
            "",
            f"Graag betalen binnen {contract.payment_days} dagen onder vermelding van het "
            f"factuurnummer. Vragen over deze factuur: {BILLING_MAIL}",
        ]
    else:
        lines += [
            f"Invoice number: {inv.number}",
            f"Invoice date: {day(inv.issued, 'en')}",
            f"Due date: {day(inv.due, 'en')}",
            f"Customer: {c.name}",
            f"Attn: {c.contact} <{c.email}>",
            f"Contract: {contract.number}",
            f"Purchase order: {inv.po}",
            f"Period: Q{inv.quarter} {inv.year} ({months_phrase(inv.year, inv.quarter, 'en')})",
            "",
            plan_line,
        ]
        if inv.discount:
            lines.append(
                f"Contract discount {permille_pct(contract.discount_permille, 'en')}: "
                f"{money(-inv.discount, 'en')}"
            )
        lines += [f"{en}: {money(cents, 'en')}" for en, _, cents in inv.extras]
        lines += [
            "",
            f"Subtotal excl. VAT: {money(inv.net, 'en')}",
            f"VAT {VAT_PERCENT}%: {money(inv.vat, 'en')}",
            f"Total incl. VAT: {money(inv.total, 'en')}",
            "",
            f"Please pay within {contract.payment_days} days and quote the invoice number. "
            f"Questions about this invoice: {BILLING_MAIL}",
        ]
    if inv.ext == "docx":
        return docx_doc(inv.doc_id, "invoice", lang, inv.issued, lines)
    return text_doc(inv.doc_id, "invoice", lang, inv.issued, "\n".join(lines))


def render_reminder(inv: Invoice) -> Doc:
    c, lang = inv.customer, inv.customer.lang
    sent = inv.due + timedelta(days=14)
    pay_by = sent + timedelta(days=7)
    if lang == "nl":
        text = f"""# Betalingsherinnering

Datum: {day(sent, "nl")}
Aan: {c.contact}, {c.name}

Volgens onze administratie is factuur {inv.number} van {day(inv.issued, "nl")} voor \
{money(inv.total, "nl")} (incl. btw), met vervaldatum {day(inv.due, "nl")}, nog niet betaald.

Wij verzoeken u het bedrag uiterlijk {day(pay_by, "nl")} over te maken onder vermelding van het \
factuurnummer. Heeft u al betaald, dan kunt u deze herinnering als niet verzonden beschouwen.

Met vriendelijke groet,
Debiteurenadministratie, {SUPPLIER}
"""
    else:
        text = f"""# Payment reminder

Date: {day(sent, "en")}
To: {c.contact}, {c.name}

Our records show that invoice {inv.number} of {day(inv.issued, "en")} for \
{money(inv.total, "en")} (incl. VAT), due on {day(inv.due, "en")}, has not been paid yet.

Please pay the amount by {day(pay_by, "en")}, quoting the invoice number. If you have already \
paid, please disregard this reminder.

Kind regards,
Accounts receivable, {SUPPLIER}
"""
    return text_doc(inv.reminder_id, "reminder", lang, sent, text)


def render_order(po: PurchaseOrder) -> Doc:
    c = po.customer
    unit = PRICES[po.year][c.plan]
    text = f"""<?xml version="1.0" encoding="UTF-8"?>
<purchaseOrder number={quoteattr(po.number)} issued="{po.issued.isoformat()}">
  <buyer>
    <name>{escape(c.name)}</name>
    <contact>{escape(c.contact)}</contact>
    <email>{c.email}</email>
    <costCentre>{po.cost_centre}</costCentre>
  </buyer>
  <supplier>
    <name>{escape(SUPPLIER)}</name>
    <email>{BILLING_MAIL}</email>
  </supplier>
  <period from="{po.year}-01-01" to="{po.year}-12-31"/>
  <line sku="{SKUS[c.plan]}" unit="user-month" quantity="{po.users * 12}" \
unitPrice="{unit // 100}.{unit % 100:02d}">Rotawick {c.plan} subscription {po.year}</line>
  <maxAmount currency="EUR">{po.max_euros}.00</maxAmount>
  <invoicing>quarterly in advance, quote {po.number} on every invoice</invoicing>
</purchaseOrder>
"""
    return text_doc(po.doc_id, "purchase-order", "en", po.issued, text)


def contract_paragraphs(k: Contract) -> list[str]:
    """The agreement, article by article, in the customer's language."""
    c = k.customer
    if c.lang == "nl":
        term = (
            f"Deze overeenkomst vervangt overeenkomst KB-C-2023-{c.index + 1:02d}."
            if k.renewal
            else "Partijen kunnen de overeenkomst schriftelijk met twee jaar verlengen."
        )
        return [
            f"Abonnementsovereenkomst {k.number}",
            f'tussen {SUPPLIER} ("Kestrelbrook") en {c.name} ("de Klant")',
            "Artikel 1. Doel",
            f"{c.name} gebruikt Rotawick voor {c.purpose('nl')}. Deze overeenkomst legt vast "
            "onder welke voorwaarden Kestrelbrook Rotawick als gehoste dienst levert, welke "
            "ondersteuning daarbij hoort en wat partijen van elkaar mogen verwachten.",
            "Artikel 2. Looptijd",
            f"Deze overeenkomst loopt van {day(k.start, 'nl')} tot en met {day(k.end, 'nl')}. "
            + term,
            "Artikel 3. Abonnement en gebruikers",
            f"De Klant neemt het Rotawick {c.plan}-abonnement af (SKU {SKUS[c.plan]}). Het aantal "
            "gebruikers wordt geteld op de eerste werkdag van elk kwartaal en voor dat kwartaal "
            "gefactureerd. Gebruikers kunnen altijd worden toegevoegd; een vermindering gaat in "
            "aan het begin van het volgende kwartaal.",
            "Artikel 4. Prijzen en indexering",
            "De prijzen volgen de Rotawick-prijslijst van het kalenderjaar waarin een kwartaal "
            "begint. Kestrelbrook kan de prijslijst eenmaal per jaar aanpassen, per 1 januari. "
            f"Voor deze overeenkomst geldt: de {k.indexation_anchor()}; een grotere stijging van "
            "de prijslijst geldt tijdens de looptijd niet voor de Klant.",
            "Artikel 5. Korting",
            f"De Klant ontvangt een contractkorting van {permille_pct(k.discount_permille, 'nl')} "
            "op de abonnementskosten. De korting geldt niet voor training, migratie of andere "
            "eenmalige diensten.",
            "Artikel 6. Facturering en betaling",
            "Kestrelbrook factureert per kwartaal vooraf. Facturen vermelden het "
            "inkoopordernummer dat de Klant aan het begin van elk kalenderjaar opgeeft. De Klant "
            f"betaalt binnen {k.payment_days} dagen na factuurdatum. Kestrelbrook stuurt een "
            "herinnering wanneer een factuur 14 dagen over de vervaldatum is.",
            "Artikel 7. Serviceniveaus",
            "Kestrelbrook streeft naar een beschikbaarheid van Rotawick van "
            f"{hundredths(k.uptime_target, 'nl')}% per kalenderkwartaal, exclusief aangekondigd "
            "onderhoud op zondagochtend tussen 06:00 en 08:00. Kestrelbrook reageert op een "
            f"incident met prioriteit 1 binnen {k.p1_hours} uur en op een incident met "
            "prioriteit 2 binnen een werkdag. Beschikbaarheid en reactietijden staan in het "
            "servicerapport van elk kwartaal.",
            "Artikel 8. Ondersteuning",
            "Ondersteuning is beschikbaar op werkdagen van 08:00 tot 18:00 via het supportportaal "
            "en per e-mail. Elke melding krijgt een ticketnummer in de vorm SUP-nnnn, dat beide "
            "partijen in alle correspondentie over de melding gebruiken.",
            "Artikel 9. Training",
            f"Het abonnement omvat {k.training_days} trainingsdagen per contractjaar. Extra "
            "trainingsdagen worden gefactureerd tegen het dagtarief van de prijslijst van dat "
            "jaar.",
            "Artikel 10. Gegevensbescherming",
            "Kestrelbrook verwerkt persoonsgegevens van medewerkers van de Klant uitsluitend in "
            "opdracht van de Klant en uitsluitend in datacenters binnen de Europese Unie. De "
            "verwerkersovereenkomst in de bijlage is van toepassing. Kestrelbrook meldt een "
            "datalek binnen 24 uur na ontdekking aan de Klant.",
            "Artikel 11. Wijzigingen in de dienst",
            "Kestrelbrook mag Rotawick verbeteren en uitbreiden. Een wijziging die bestaande "
            "functies wezenlijk beperkt, kondigt Kestrelbrook ten minste drie maanden vooraf aan. "
            "De Klant kan in dat geval de overeenkomst beëindigen tegen het moment waarop de "
            "wijziging ingaat.",
            "Artikel 12. Onderaannemers",
            "Kestrelbrook mag onderaannemers inschakelen voor hosting en back-ups, mits zij "
            "dezelfde verplichtingen nakomen als Kestrelbrook onder deze overeenkomst. Een "
            "overzicht van onderaannemers is op verzoek beschikbaar.",
            "Artikel 13. Geheimhouding",
            "Partijen houden alle informatie die zij onder deze overeenkomst van elkaar ontvangen "
            "en die als vertrouwelijk is aangemerkt of redelijkerwijs als vertrouwelijk moet "
            "worden begrepen geheim. Deze verplichting loopt twee jaar na het einde van de "
            "overeenkomst door.",
            "Artikel 14. Aansprakelijkheid",
            f"De totale aansprakelijkheid van Kestrelbrook onder deze overeenkomst is "
            f"{k.liability_anchor()}, behalve bij opzet of grove nalatigheid. Kestrelbrook is "
            "niet aansprakelijk voor indirecte schade, waaronder gederfde winst en gemiste "
            "besparingen.",
            "Artikel 15. Beëindiging",
            "Elke partij kan deze overeenkomst tegen het einde van de looptijd opzeggen met een "
            f"opzegtermijn van {k.notice_months} maand{'en' if k.notice_months > 1 else ''}. De "
            "Klant kan eerder opzeggen wanneer Kestrelbrook in twee opeenvolgende kwartalen de "
            "beschikbaarheidsnorm niet haalt.",
            "Artikel 16. Toepasselijk recht",
            "Op deze overeenkomst is Nederlands recht van toepassing.",
            f"Getekend namens {SUPPLIER}: {ACCOUNT_MANAGER}, accountmanager",
            f"Getekend namens {c.name}: {c.contact}",
        ]
    term = (
        f"It replaces agreement KB-C-2023-{c.index + 1:02d}."
        if k.renewal
        else "The parties may renew it for two more years by written agreement."
    )
    return [
        f"Subscription agreement {k.number}",
        f'between {SUPPLIER} ("Kestrelbrook") and {c.name} ("the Customer")',
        "Article 1. Purpose",
        f"{c.name} uses Rotawick for {c.purpose('en')}. This agreement sets out the terms under "
        "which Kestrelbrook provides Rotawick as a hosted service, the support that comes with "
        "it, and what both parties may expect from each other.",
        "Article 2. Term",
        f"This agreement runs from {day(k.start, 'en')} up to and including "
        f"{day(k.end, 'en')}. " + term,
        "Article 3. Plan and users",
        f"The Customer subscribes to the Rotawick {c.plan} plan (SKU {SKUS[c.plan]}). The number "
        "of users is counted on the first working day of each quarter and invoiced for that "
        "quarter. Users may be added at any time; a reduction takes effect at the start of the "
        "next quarter.",
        "Article 4. Prices and indexation",
        "Prices follow the Rotawick price list of the calendar year in which a quarter starts. "
        "Kestrelbrook may adjust the price list once a year, on 1 January. For this agreement "
        f"the {k.indexation_anchor()}; a larger increase of the price list does not apply to "
        "the Customer during the term.",
        "Article 5. Discount",
        f"The Customer receives a contract discount of {permille_pct(k.discount_permille, 'en')} "
        "on the subscription fees. The discount does not apply to training, migration or other "
        "one-off services.",
        "Article 6. Invoicing and payment",
        "Kestrelbrook invoices quarterly in advance. Invoices quote the purchase order number "
        "that the Customer provides at the start of each calendar year. The Customer pays within "
        f"{k.payment_days} days of the invoice date. Kestrelbrook sends a reminder when an "
        "invoice is 14 days overdue.",
        "Article 7. Service levels",
        "Kestrelbrook aims for an availability of Rotawick of "
        f"{hundredths(k.uptime_target, 'en')}% per calendar quarter, excluding announced "
        "maintenance on Sunday mornings between 06:00 and 08:00. "
        f"Kestrelbrook responds to a priority 1 incident within {k.p1_hours} hours and "
        "to a priority 2 incident within one working day. Availability and response times are "
        "reported in the quarterly service report.",
        "Article 8. Support",
        "Support is available on working days from 08:00 to 18:00 through the support portal and "
        "by email. Every request receives a ticket number of the form SUP-nnnn, which both "
        "parties use in all correspondence about the request.",
        "Article 9. Training",
        f"The subscription includes {k.training_days} training days per contract year. "
        "Additional training days are invoiced at the day rate of the price list of that year.",
        "Article 10. Data protection",
        "Kestrelbrook processes personal data of the Customer's employees only on the Customer's "
        "instructions and only in data centres within the European Union. The data processing "
        "agreement attached to this agreement applies. Kestrelbrook reports a personal data "
        "breach to the Customer within 24 hours of discovering it.",
        "Article 11. Changes to the service",
        "Kestrelbrook may improve and extend Rotawick. Kestrelbrook announces a change that "
        "substantially limits existing functions at least three months in advance. In that case "
        "the Customer may end the agreement as of the date the change takes effect.",
        "Article 12. Subcontractors",
        "Kestrelbrook may engage subcontractors for hosting and backups, provided they meet the "
        "same obligations as Kestrelbrook under this agreement. A list of subcontractors is "
        "available on request.",
        "Article 13. Confidentiality",
        "Both parties keep confidential all information they receive from each other under this "
        "agreement that is marked as confidential or should reasonably be understood to be "
        "confidential. This obligation continues for two years after the end of the agreement.",
        "Article 14. Liability",
        f"Kestrelbrook's total liability under this agreement is {k.liability_anchor()}, except "
        "in case of intent or gross negligence. Kestrelbrook is not liable for indirect damage, "
        "including lost profit and lost savings.",
        "Article 15. Termination",
        "Either party may terminate this agreement at the end of the term with a notice period "
        f"of {k.notice_months} month{'s' if k.notice_months > 1 else ''}. The Customer may "
        "terminate earlier if Kestrelbrook misses the availability target in two consecutive "
        "quarters.",
        "Article 16. Governing law",
        "This agreement is governed by Dutch law.",
        f"Signed for {SUPPLIER}: {ACCOUNT_MANAGER}, account manager",
        f"Signed for {c.name}: {c.contact}",
    ]


def render_summary(k: Contract) -> Doc:
    c = k.customer
    nl = c.lang == "nl"
    previous = f"KB-C-2023-{c.index + 1:02d}"
    if nl:
        renewal = f" (verlenging van {previous})" if k.renewal else ""
        rows = [
            ("Abonnement", f"{c.plan} ({SKUS[c.plan]})"),
            ("Contractkorting", permille_pct(k.discount_permille, "nl")),
            ("Betaaltermijn", f"{k.payment_days} dagen"),
            ("Beschikbaarheidsnorm", f"{hundredths(k.uptime_target, 'nl')}% per kwartaal"),
            ("Reactietijd prioriteit 1", f"{k.p1_hours} uur"),
            ("Inbegrepen trainingsdagen", f"{k.training_days} per jaar"),
            ("Maximale indexering", f"{hundredths(k.indexation_cap, 'nl')}% per jaar"),
            ("Aansprakelijkheidslimiet", f"{euros(k.liability_cap, 'nl')} per jaar"),
            ("Opzegtermijn", f"{k.notice_months} maand{'en' if k.notice_months > 1 else ''}"),
        ]
        head = [
            f"# Contractsamenvatting {k.number}",
            "",
            f"Klant: {c.name} (contactpersoon: {c.contact})",
            f"Looptijd: {day(k.start, 'nl')} t/m {day(k.end, 'nl')}{renewal}",
            "",
            "| Onderwerp | Afspraak |",
            "|---|---|",
        ]
        tail = f"De volledige tekst staat in de getekende overeenkomst ({k.number}.docx)."
    else:
        renewal = f" (renewal of {previous})" if k.renewal else ""
        rows = [
            ("Plan", f"{c.plan} ({SKUS[c.plan]})"),
            ("Contract discount", permille_pct(k.discount_permille, "en")),
            ("Payment term", f"{k.payment_days} days"),
            ("Availability target", f"{hundredths(k.uptime_target, 'en')}% per quarter"),
            ("Response time priority 1", f"{k.p1_hours} hours"),
            ("Training days included", f"{k.training_days} per year"),
            ("Maximum indexation", f"{hundredths(k.indexation_cap, 'en')}% per year"),
            ("Liability cap", f"{euros(k.liability_cap, 'en')} per year"),
            ("Notice period", f"{k.notice_months} month{'s' if k.notice_months > 1 else ''}"),
        ]
        head = [
            f"# Contract summary {k.number}",
            "",
            f"Customer: {c.name} (contact: {c.contact})",
            f"Term: {day(k.start, 'en')} - {day(k.end, 'en')}{renewal}",
            "",
            "| Term | Value |",
            "|---|---|",
        ]
        tail = f"The full text is in the signed agreement ({k.number}.docx)."
    lines = head + [f"| {a} | {b} |" for a, b in rows] + ["", tail]
    return text_doc(k.summary_id, "contract-summary", c.lang, k.start, "\n".join(lines))


def ticket_texts(t: Ticket) -> tuple[str, str]:
    """(problem, resolution) of a ticket in the customer's language."""
    lang = t.customer.lang
    meaning = ERRORS[t.code][1 if lang == "nl" else 0]
    team = TEAMS[lang][t.team]
    n = 2 + t.detail % 9
    fix_day = day(t.closed, lang)
    when = day(t.closed + timedelta(days=60 + t.detail % 90), lang)
    cc = f"CC-{4400 + 10 * t.customer.index + t.detail % 7}"
    if lang == "nl":
        action = {
            "RW-53": "het draaien van de salarisexport",
            "RW-61": "het inloggen met single sign-on",
        }.get(t.code[:5], "het publiceren van het rooster")
        problem = (
            f"Bij {action} voor het team {team} toont Rotawick foutcode {t.code}: {meaning}. "
            "De planners kunnen pas verder als dit is opgelost."
        )
        fixes = {
            "RW-4417": f"Het verlof van medewerker {1000 + t.detail} was goedgekeurd nadat de "
            "dienst al was gepland. De planner heeft de dienst verwijderd en het rooster opnieuw "
            "gepubliceerd; daarna was de fout weg.",
            "RW-4471": f"Voor het team {team} stond de weekgrens op 36 uur, terwijl de cao "
            f"{36 + n % 5} uur toestaat. Support heeft de grens voor dat team verhoogd.",
            "RW-4714": f"Het terugkerende sjabloon '{team}-rotatie' had geen einddatum. Support "
            f"heeft de einddatum op {when} gezet, waarna het rooster gepubliceerd kon worden.",
            "RW-5230": f"De agendakoppeling van het team {team} was verlopen. De klant heeft de "
            f"koppeling opnieuw gemaakt; het token wordt nu elke {n * 10} dagen vernieuwd.",
            "RW-5203": f"{n} externe afspraken overlapten met geplande diensten. Support heeft "
            "externe agenda's op alleen-bezet gezet, zodat ze het publiceren niet meer blokkeren.",
            "RW-5320": f"De salarisexport gebruikte kostenplaats {cc}, die het salarissysteem niet "
            f"kende. Na het koppelen van de kostenplaats is de export op {fix_day} opnieuw "
            "gedraaid.",
            "RW-6102": f"De klok van de identiteitsprovider liep {n * 7} seconden voor. Nadat de "
            "IT-afdeling van de klant de klok had gesynchroniseerd, werkte single sign-on weer.",
            "RW-6120": f"De groep '{team}' ontbrak in de provisioning. Support heeft de groep "
            f"toegevoegd en de {n} nieuwe medewerkers konden dezelfde dag inloggen.",
        }
    else:
        action = {
            "RW-53": "running the payroll export",
            "RW-61": "logging in with single sign-on",
        }.get(t.code[:5], "publishing the roster")
        problem = (
            f"When {action} for the {team} team, Rotawick shows error {t.code}: {meaning}. "
            "The planners are blocked until this is solved."
        )
        fixes = {
            "RW-4417": f"The leave of employee {1000 + t.detail} had been approved after the "
            "shift was planned. The planner removed the shift and published the roster again, "
            "after which the error cleared.",
            "RW-4471": f"The {team} team had a weekly limit of 36 hours, while the collective "
            f"agreement allows {36 + n % 5}. Support raised the limit for that team.",
            "RW-4714": f"The recurring template '{team} rotation' had no end date. Support set "
            f"the end date to {when}, after which the roster could be published.",
            "RW-5230": f"The calendar connection of the {team} team had expired. The customer "
            f"reconnected it; the token now renews every {n * 10} days.",
            "RW-5203": f"{n} external appointments overlapped with planned shifts. Support set "
            "external calendars to busy-only, so they no longer block publishing.",
            "RW-5320": f"The payroll export used cost centre {cc}, which the payroll system did "
            f"not know. After the cost centre was mapped, the export ran again on {fix_day}.",
            "RW-6102": f"The identity provider's clock was {n * 7} seconds ahead. After the "
            "customer's IT department synchronised it, single sign-on worked again.",
            "RW-6120": f"The group '{team}' was missing from provisioning. Support added the "
            f"group and the {n} new employees could log in the same day.",
        }
    return problem, fixes[t.code]


def render_ticket(t: Ticket) -> Doc:
    c, lang = t.customer, t.customer.lang
    problem, fix = ticket_texts(t)
    priority = ERRORS[t.code][4]
    labels = (
        ("Klant", "Gemeld door", "Geopend", "Gesloten", "Prioriteit", "Foutcode", "Probleem",
         "Oplossing")
        if lang == "nl"
        else ("Customer", "Reported by", "Opened", "Closed", "Priority", "Error code", "Problem",
              "Resolution")
    )  # fmt: skip
    fields = [
        (labels[0], c.name),
        (labels[1], f"{c.contact} <{c.email}>"),
        (labels[2], day(t.opened, lang)),
        (labels[3], day(t.closed, lang)),
        (labels[4], priority),
        (labels[5], t.code),
    ]
    title = f"Ticket {t.number}"
    if t.ext == "html":
        rows = "\n".join(f"<tr><th>{escape(a)}</th><td>{escape(b)}</td></tr>" for a, b in fields)
        text = f"""<!DOCTYPE html>
<html lang="{lang}">
<head><meta charset="utf-8"><title>{title}</title></head>
<body>
<h1>{title}</h1>
<table>
{rows}
</table>
<h2>{labels[6]}</h2>
<p>{escape(problem)}</p>
<h2>{labels[7]}</h2>
<p>{escape(fix)}</p>
<p>Exported from the Kestrelbrook support portal.</p>
</body>
</html>
"""
    elif t.ext == "md":
        head = "\n".join(f"- {a}: {b}" for a, b in fields)
        text = f"# {title}\n\n{head}\n\n## {labels[6]}\n\n{problem}\n\n## {labels[7]}\n\n{fix}\n"
    else:
        head = "\n".join(f"{a}: {b}" for a, b in fields)
        text = f"{title}\n{head}\n\n{labels[6]}\n{problem}\n\n{labels[7]}\n{fix}\n"
    return text_doc(t.doc_id, "ticket", lang, t.opened, text)


DECISIONS = {
    "en": (
        "The customer joins the pilot of the shift-swap module from the next quarter.",
        "The number of included training days stays as agreed in the contract.",
        "The customer moves its calendar connection to the new connector before the next review.",
        "Kestrelbrook also sends the quarterly service report to the customer's IT department.",
        "The customer removes inactive user accounts before the next invoice date.",
    ),
    "nl": (
        "De klant doet vanaf het volgende kwartaal mee aan de pilot van de ruildienstenmodule.",
        "Het aantal inbegrepen trainingsdagen blijft zoals in het contract afgesproken.",
        "De klant zet de agendakoppeling voor de volgende review over op de nieuwe connector.",
        "Kestrelbrook stuurt het servicerapport per kwartaal ook naar de IT-afdeling van de klant.",
        "De klant ruimt inactieve gebruikersaccounts op voor de volgende factuurdatum.",
    ),
}
FILLERS: dict[str, tuple[tuple[str, str], ...]] = {
    "en": (
        (
            "Satisfaction",
            "The planners at {name} are broadly satisfied with Rotawick. They value that a "
            "published roster reaches every employee's phone within minutes and that swaps are "
            "visible to the whole team. They find the monthly overview slow when many teams are "
            "selected, and they would like the print layout to show the cost centre of every "
            "shift. Kestrelbrook explained that the monthly overview is being rewritten and that "
            "a faster version is expected within two releases. The planners rate Rotawick "
            "{score} out of 10.",
        ),
        (
            "Roadmap discussion",
            "Kestrelbrook presented the roadmap for the coming half year: a new availability "
            "screen for employees, better rules for rest periods between night and day shifts, "
            "and an export of planned hours per cost centre. {name} is most interested in the "
            "rest-period rules, because their planners now check these by hand. They asked "
            "whether the rules can be set per team; Kestrelbrook confirmed that this is the "
            "plan, and that the {plan} plan includes the feature without extra cost.",
        ),
        (
            "Planning practice",
            "The planners of {name} publish the roster four weeks ahead and freeze it two weeks "
            "ahead. Changes inside the frozen period go through a team lead. This works well, "
            "but the number of last-minute changes rose in the last months, mostly because of "
            "sickness. Kestrelbrook suggested a stand-by pool in Rotawick, so that a planner can "
            "fill an open shift with one action instead of calling around. The customer will "
            "discuss this with the team leads before the next review.",
        ),
        (
            "Open points",
            "Some employees of {name} still receive notifications by email as well as in the "
            "app, which they find confusing. Kestrelbrook explained that every employee can "
            "switch email notifications off in the app settings, and that an administrator can "
            "change the default for new accounts. The customer will change the default. A "
            "second point concerns employees who work for two teams: their hours are counted "
            "per team, which makes the weekly limit hard to check.",
        ),
        (
            "Integrations",
            "{name} connects Rotawick to its payroll system and to the team calendars. The "
            "payroll connection runs every night and reports errors by email to the planners. "
            "The customer asked whether these reports can also go to the salary administration "
            "directly. Kestrelbrook will check whether a second recipient can be added without "
            "a change in the connector, and otherwise plan it for a later release.",
        ),
        (
            "Usage of the mobile app",
            "Most employees of {name} use the mobile app to see their roster and to swap shifts. "
            "The share of employees who use the app every week went up compared with the "
            "previous review. Older devices sometimes fail to show the roster after an update; "
            "Kestrelbrook advised to keep the app up to date and shared the list of supported "
            "versions. The customer will include the list in the onboarding of new employees.",
        ),
    ),
    "nl": (
        (
            "Tevredenheid",
            "De planners van {name} zijn over het algemeen tevreden over Rotawick. Ze waarderen "
            "dat een gepubliceerd rooster binnen enkele minuten op de telefoon van elke "
            "medewerker staat en dat ruilingen voor het hele team zichtbaar zijn. Het "
            "maandoverzicht vinden ze traag als veel teams geselecteerd zijn, en ze willen in de "
            "afdruk de kostenplaats van elke dienst zien. Kestrelbrook legde uit dat het "
            "maandoverzicht wordt herschreven en dat een snellere versie binnen twee releases "
            "wordt verwacht. De planners geven Rotawick een {score}.",
        ),
        (
            "Roadmap",
            "Kestrelbrook presenteerde de roadmap voor het komende halfjaar: een nieuw "
            "beschikbaarheidsscherm voor medewerkers, betere regels voor rusttijden tussen "
            "nacht- en dagdiensten en een export van geplande uren per kostenplaats. {name} is "
            "vooral geïnteresseerd in de rusttijdregels, omdat de planners die nu met de hand "
            "controleren. Ze vroegen of de regels per team in te stellen zijn; Kestrelbrook "
            "bevestigde dat dat de bedoeling is en dat het {plan}-abonnement de functie zonder "
            "meerprijs bevat.",
        ),
        (
            "Planningspraktijk",
            "De planners van {name} publiceren het rooster vier weken vooruit en zetten het twee "
            "weken vooruit vast. Wijzigingen in de vaste periode lopen via een teamleider. Dat "
            "werkt goed, maar het aantal wijzigingen op het laatste moment is de afgelopen "
            "maanden gestegen, vooral door ziekte. Kestrelbrook stelde een invalpool in Rotawick "
            "voor, zodat een planner een open dienst met één handeling kan vullen in plaats van "
            "rond te bellen. De klant bespreekt dit voor de volgende review met de teamleiders.",
        ),
        (
            "Openstaande punten",
            "Sommige medewerkers van {name} krijgen meldingen zowel per e-mail als in de app, "
            "wat verwarrend is. Kestrelbrook legde uit dat elke medewerker e-mailmeldingen in de "
            "app-instellingen kan uitzetten en dat een beheerder de standaard voor nieuwe "
            "accounts kan wijzigen. De klant past de standaard aan. Een tweede punt betreft "
            "medewerkers die voor twee teams werken: hun uren tellen per team, waardoor de "
            "weekgrens lastig te controleren is.",
        ),
        (
            "Koppelingen",
            "{name} koppelt Rotawick aan het salarissysteem en aan de teamagenda's. De "
            "salariskoppeling draait elke nacht en meldt fouten per e-mail aan de planners. De "
            "klant vroeg of die meldingen ook rechtstreeks naar de salarisadministratie kunnen. "
            "Kestrelbrook zoekt uit of een tweede ontvanger kan worden toegevoegd zonder "
            "aanpassing van de connector, en plant het anders voor een latere release.",
        ),
        (
            "Gebruik van de mobiele app",
            "De meeste medewerkers van {name} gebruiken de mobiele app om hun rooster te zien en "
            "diensten te ruilen. Het aandeel medewerkers dat de app elke week gebruikt, is "
            "gestegen ten opzichte van de vorige review. Oudere toestellen tonen na een update "
            "soms het rooster niet; Kestrelbrook adviseerde de app actueel te houden en deelde "
            "de lijst met ondersteunde versies. De klant neemt die lijst op in de onboarding van "
            "nieuwe medewerkers.",
        ),
    ),
}


def review_lines(r: Review, world: World, *, draft: bool = False) -> list[str]:
    """The review as Markdown lines (also the paragraphs of the Word version)."""
    c, lang = r.customer, r.customer.lang
    nl = lang == "nl"
    first = date(r.year, 1 if r.half == 1 else 7, 1)
    last = date(r.year, 6, 30) if r.half == 1 else date(r.year, 12, 31)
    tickets = [t for t in world.tickets if t.customer is c and first <= t.opened <= r.held]
    codes = ", ".join(f"{t.number} ({t.code})" for t in tickets)
    training = r.draft_training_days if draft else r.training_days
    topic = TOPICS[lang][r.topic]
    held = r.held - timedelta(days=7) if draft else r.held
    present = (
        f"{c.contact} ({c.name}), {ACCOUNT_MANAGER} (Kestrelbrook), {SUPPORT_LEAD} (Kestrelbrook)"
    )
    lines: list[str] = []
    if nl:
        lines += [
            f"# {'CONCEPT - ' if draft else ''}Accountreview {c.name}",
            "",
            f"Datum: {day(held, 'nl')}",
            f"Periode: {day(first, 'nl')} t/m {day(last, 'nl')}",
            f"Aanwezig: {present}",
        ]
        if draft:
            lines.append("Status: concept, nog niet gecontroleerd door de klant")
        lines += ["", "## Besluiten", ""]
        if r.half == 1:
            dagen = "dag" if training == 1 else "dagen"
            lines.append(
                f"- Er zijn {training} extra trainings{dagen} afgesproken over {topic}, "
                "gefactureerd tegen het dagtarief van de prijslijst."
            )
        else:
            lines.append(
                f"- Kestrelbrook geeft een {r.credit_anchor()} vanwege de reactietijden van "
                "support in dit halfjaar. Die wordt verrekend op de volgende factuur."
            )
        lines += [f"- {DECISIONS['nl'][r.decision]}", "", "## Gebruik", ""]
        lines.append(
            f"Rotawick had {r.users} actieve gebruikers. In deze periode "
            + (
                "is 1 supportmelding"
                if len(tickets) == 1
                else f"zijn {len(tickets)} supportmeldingen"
            )
            + " geopend"
            + (f": {codes}." if codes else ".")
        )
    else:
        lines += [
            f"# {'DRAFT - ' if draft else ''}Account review {c.name}",
            "",
            f"Date: {day(held, 'en')}",
            f"Covers: {day(first, 'en')} - {day(last, 'en')}",
            f"Present: {present}",
        ]
        if draft:
            lines.append("Status: draft, not yet checked by the customer")
        lines += ["", "## Decisions", ""]
        if r.half == 1:
            days = "day" if training == 1 else "days"
            lines.append(
                f"- {training} extra training {days} are agreed on {topic}, invoiced at the day "
                "rate of the price list."
            )
        else:
            lines.append(
                f"- Kestrelbrook grants a {r.credit_anchor()} for the support response times in "
                "this half year. It is settled on the next invoice."
            )
        lines += [f"- {DECISIONS['en'][r.decision]}", "", "## Usage", ""]
        lines.append(
            f"Rotawick had {r.users} active users. "
            + (
                "1 support ticket was"
                if len(tickets) == 1
                else f"{len(tickets)} support tickets were"
            )
            + " opened in this period"
            + (f": {codes}." if codes else ".")
        )
    fillers = r.fillers if r.half == 2 else r.fillers[:1]
    for i in fillers:
        heading, body = FILLERS[lang][i]
        lines += ["", f"## {heading}", ""]
        lines.append(body.format(name=c.name, plan=c.plan, score=r.score))
    lines += ["", "## Actiepunten" if nl else "## Action items", ""]
    if r.half == 2:
        lines.append(
            f"- Kestrelbrook organiseert een {r.workshop_anchor()} voor de planners van "
            f"{c.name}. Eigenaar: {ACCOUNT_MANAGER}."
            if nl
            else f"- Kestrelbrook organises a {r.workshop_anchor()} for the planners of "
            f"{c.name}. Owner: {ACCOUNT_MANAGER}."
        )
    lines.append(
        f"- {SUPPORT_LEAD} loopt de open meldingen van dit halfjaar nog een keer na."
        if nl
        else f"- {SUPPORT_LEAD} checks the open tickets of this half year once more."
    )
    lines.append(
        f"- {c.contact} bevestigt het inkoopordernummer voor het volgende jaar."
        if nl
        else f"- {c.contact} confirms the purchase order number for the next year."
    )
    return lines


def render_review(r: Review, world: World) -> list[Doc]:
    lines = review_lines(r, world)
    lang = r.customer.lang
    if not r.final_docx:
        return [text_doc(r.doc_id, "account-review", lang, r.held, "\n".join(lines))]
    paragraphs = [line.lstrip("#- ").strip() for line in lines if line.strip()]
    draft = review_lines(r, world, draft=True)
    return [
        docx_doc(r.doc_id, "account-review", lang, r.held, paragraphs),
        text_doc(
            r.draft_id, "account-review-draft", lang, r.held - timedelta(days=7), "\n".join(draft)
        ),
    ]


def _response(rep: ServiceReport, index: int) -> str:
    """Average first response in hours (``2.5``), or "" for a customer without tickets."""
    if not rep.tickets[index]:
        return ""
    return f"{rep.response_tenths[index] / 10:.1f}"


def render_report(rep: ServiceReport) -> list[Doc]:
    start, end = quarter_start(rep.year, rep.quarter), quarter_end(rep.year, rep.quarter)
    prepared = end + timedelta(days=4)
    uptime = hundredths(rep.uptime, "en")
    rows = "\n".join(
        f"<tr><td>{escape(c.name)}</td><td>{rep.tickets[c.index]}</td>"
        f"<td>{_response(rep, c.index) or '-'}</td></tr>"
        for c in CUSTOMERS
    )
    title = f"Rotawick service report Q{rep.quarter} {rep.year}"
    html = f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>{title}</title></head>
<body>
<h1>Rotawick service report, {ORDINALS["en"][rep.quarter - 1]} quarter of {rep.year}</h1>
<p>Period: {day(start, "en")} - {day(end, "en")}. Prepared by {escape(SUPPLIER)} on \
{day(prepared, "en")}.</p>
<h2>Availability</h2>
<p>Measured availability of Rotawick: {uptime}%. Announced maintenance windows: \
{rep.maintenance_windows}. Priority 1 incidents: {rep.p1_incidents}.</p>
<h2>Support per customer</h2>
<table>
<tr><th>Customer</th><th>Tickets opened</th><th>Average first response (hours)</th></tr>
{rows}
</table>
</body>
</html>
"""
    docs = [text_doc(rep.html_id, "service-report", "en", prepared, html)]
    if rep.json_id:
        data = {
            "title": title,
            "period": {"from": start.isoformat(), "to": end.isoformat()},
            "prepared": prepared.isoformat(),
            "availability_percent": float(uptime),
            "maintenance_windows": rep.maintenance_windows,
            "p1_incidents": rep.p1_incidents,
            "customers": [
                {
                    "name": c.name,
                    "tickets_opened": rep.tickets[c.index],
                    "avg_first_response_hours": (
                        float(_response(rep, c.index)) if rep.tickets[c.index] else None
                    ),
                }
                for c in CUSTOMERS
            ],
        }
        text = json.dumps(data, indent=2, ensure_ascii=False)
        docs.append(text_doc(rep.json_id, "service-report", "en", prepared, text))
    return docs


def price_list_ids(year: int) -> tuple[str, str]:
    """(JSON, Markdown) price list of a year."""
    return f"pricing/price-list-{year}.json", f"pricing/prices-{year}.md"


def render_prices(year: int) -> list[Doc]:
    json_id, md_id = price_list_ids(year)
    valid = date(year, 1, 1)
    plans = [
        {
            "sku": SKUS[p],
            "name": p,
            "price_per_user_per_month": PRICES[year][p] / 100,
            "max_users": MAX_USERS[p],
        }
        for p in PLANS
    ]
    data = {
        "title": f"Rotawick price list {year}",
        "currency": "EUR",
        "valid_from": valid.isoformat(),
        "annual_discount_percent": ANNUAL_DISCOUNT[year],
        "training_day_rate": TRAINING_DAY_CENTS[year] / 100,
        "plans": plans,
    }
    lang = "nl" if year % 2 == 0 else "en"
    if lang == "nl":
        rows = [
            f"| {p} | {SKUS[p]} | {money(PRICES[year][p], 'nl')} | {MAX_USERS[p] or 'onbeperkt'} |"
            for p in PLANS
        ]
        md = [
            f"# Rotawick-prijzen {year}",
            "",
            f"Geldig vanaf {day(valid, 'nl')}. Alle prijzen in euro, exclusief btw.",
            "",
            "| Abonnement | SKU | Per gebruiker per maand | Max. gebruikers |",
            "|---|---|---|---|",
            *rows,
            "",
            f"Wie een heel jaar vooruit betaalt, krijgt {ANNUAL_DISCOUNT[year]}% korting. Een "
            f"trainingsdag kost {money(TRAINING_DAY_CENTS[year], 'nl')}.",
        ]
    else:
        rows = [
            f"| {p} | {SKUS[p]} | {money(PRICES[year][p], 'en')} | {MAX_USERS[p] or 'unlimited'} |"
            for p in PLANS
        ]
        md = [
            f"# Rotawick prices {year}",
            "",
            f"Valid from {day(valid, 'en')}. All prices in EUR, excluding VAT.",
            "",
            "| Plan | SKU | Per user per month | Max. users |",
            "|---|---|---|---|",
            *rows,
            "",
            f"Paying for a whole year in advance gives a discount of {ANNUAL_DISCOUNT[year]}%. A "
            f"training day costs {money(TRAINING_DAY_CENTS[year], 'en')}.",
        ]
    return [
        text_doc(json_id, "price-list", "en", valid, json.dumps(data, indent=2)),
        text_doc(md_id, "price-list", lang, valid, "\n".join(md)),
    ]


def build_corpus(world: World | None = None) -> list[Doc]:
    """Every document, sorted by id."""
    world = world or build_world()
    docs: list[Doc] = []
    for k in world.contracts.values():
        docs.append(
            docx_doc(k.doc_id, "contract", k.customer.lang, k.start, contract_paragraphs(k))
        )
        docs.append(render_summary(k))
    for (ci, qi), inv in world.invoices.items():
        docs.append(render_invoice(inv))
        if (ci, qi) in world.late:
            docs.append(render_reminder(inv))
    docs += [render_order(po) for po in world.orders.values()]
    docs += [render_ticket(t) for t in world.tickets]
    for r in world.reviews.values():
        docs += render_review(r, world)
    for rep in world.reports.values():
        docs += render_report(rep)
    for year in YEARS:
        docs += render_prices(year)
    docs.sort(key=lambda d: d.id)
    ids = [d.id for d in docs]
    if len(set(ids)) != len(ids):
        raise AssertionError("duplicate document ids")
    return docs


# --- Questions -------------------------------------------------------------------------------


@dataclass
class Q:
    """One judged question, in the format of ``tools/eval_retrieval.py``."""

    id: str
    kinds: list[str]
    question: str
    relevant: dict[str, int]
    history: list[str] = field(default_factory=list)
    standalone: str = ""
    span: list[str] = field(default_factory=list)


def _with_reminder(world: World, inv: Invoice, grade: int = 2) -> dict[str, int]:
    rel = {inv.doc_id: 3}
    if (inv.customer.index, (inv.year - 2023) * 4 + inv.quarter - 1) in world.late:
        rel[inv.reminder_id] = grade
    return rel


def _quarter_phrase(year: int, quarter: int, lang: str, style: int) -> str:
    if lang == "nl":
        return (
            f"het {ORDINALS['nl'][quarter - 1]} kwartaal van {year}"
            if style % 2
            else f"Q{quarter} {year}"
        )
    return (
        f"the {ORDINALS['en'][quarter - 1]} quarter of {year}"
        if style % 2
        else f"Q{quarter} {year}"
    )


def exact_term_questions(world: World) -> list[Q]:
    out: list[Q] = []
    for j in range(8):
        inv = world.invoices[(j % 6, (j * 5 + 3) % 16)]
        text = (
            f"What is the total amount including VAT on invoice {inv.number}?",
            f"Wat is het totaalbedrag inclusief btw van factuur {inv.number}?",
            f"Which customer received invoice {inv.number}, and for which period?",
            f"Naar welke inkooporder verwijst factuur {inv.number}?",
        )[j % 4]
        out.append(
            Q(f"lg-exact-{inv.number.lower()}", ["exact-term"], text, _with_reminder(world, inv))
        )
    for j in range(8):
        t = world.tickets[(j * 9 + 4) % len(world.tickets)]
        text = (
            f"How was ticket {t.number} resolved?",
            f"Which error code was reported in ticket {t.number}?",
            f"Hoe is melding {t.number} opgelost?",
            f"When was support ticket {t.number} closed?",
        )[j % 4]
        out.append(Q(f"lg-exact-{t.number.lower()}", ["exact-term"], text, {t.doc_id: 3}))
    totals: dict[int, list[Invoice]] = {}
    for inv in world.invoices.values():
        totals.setdefault(inv.total, []).append(inv)
    picked = 0
    for j in range(len(world.invoices)):
        inv = world.invoices[((j * 7 + 5) % 6, (j * 11 + 2) % 16)]
        if len(totals[inv.total]) != 1 or any(q.id.endswith(inv.number.lower()) for q in out):
            continue
        lang = inv.customer.lang
        amount = money(inv.total, lang)
        text = (
            f"Welke factuur heeft een totaalbedrag van {amount}?"
            if lang == "nl"
            else f"Which invoice has a total of {amount}?"
        )
        rel = _with_reminder(world, inv)
        out.append(Q(f"lg-exact-amount-{inv.number.lower()}", ["exact-term"], text, rel))
        picked += 1
        if picked == 4:
            break
    for ci, year in ((4, 2024), (3, 2026)):
        po = world.orders[(ci, year)]
        text = f"What is the maximum amount of purchase order {po.number}?"
        out.append(Q(f"lg-exact-{po.number.lower()}", ["exact-term"], text, {po.doc_id: 3}))
    for ci, term in ((2, 1), (5, 0)):
        k = world.contracts[(ci, term)]
        text = (
            f"Welke opzegtermijn geldt onder contract {k.number}?"
            if k.customer.lang == "nl"
            else f"What notice period applies under contract {k.number}?"
        )
        out.append(
            Q(f"lg-exact-{k.number.lower()}", ["exact-term"], text, {k.doc_id: 3, k.summary_id: 3})
        )
    return out


def period_questions(world: World) -> list[Q]:
    out: list[Q] = []
    for j in range(8):
        inv = world.invoices[(j % 6, (j * 3 + 5) % 16)]
        c = inv.customer
        lang = c.lang if j % 2 == 0 else "en"
        phrase = _quarter_phrase(inv.year, inv.quarter, lang, j // 2)
        text = (
            f"Wat heeft {c.name} betaald voor {phrase}, inclusief btw?"
            if lang == "nl"
            else f"How much did {c.name} pay for {phrase}, VAT included?"
        )
        out.append(
            Q(f"lg-period-invoice-{c.slug}-{inv.year}-q{inv.quarter}", ["period"], text,
              _with_reminder(world, inv))
        )  # fmt: skip
    for year, quarter in ((2023, 2), (2023, 4), (2024, 1), (2024, 3), (2025, 2), (2026, 1)):
        rep = world.reports[(year, quarter)]
        rel = {rep.html_id: 3}
        if rep.json_id:
            rel[rep.json_id] = 3
        text = (
            f"What availability did Rotawick reach in the {ORDINALS['en'][quarter - 1]} quarter "
            f"of {year}?"
            if quarter % 2
            else "Hoe hoog was de beschikbaarheid van Rotawick in "
            f"{_quarter_phrase(year, quarter, 'nl', 1)}?"
        )
        out.append(Q(f"lg-period-uptime-{year}-q{quarter}", ["period"], text, rel))
    for ci, year, half in (
        (0, 2024, 1),
        (1, 2023, 2),
        (2, 2023, 1),
        (3, 2025, 2),
        (4, 2024, 1),
        (5, 2026, 2),
    ):
        r = world.reviews[(ci, year, half)]
        c = r.customer
        if c.lang == "nl":
            phrase = f"de eerste helft van {year}" if half == 1 else f"december {year}"
            text = f"Wat is er besloten in de accountreview met {c.name} over {phrase}?"
        else:
            phrase = f"the first half of {year}" if half == 1 else f"the end of {year}"
            text = f"What was decided in the account review with {c.name} for {phrase}?"
        out.append(Q(f"lg-period-review-{c.slug}-{year}-h{half}", ["period"], text, {r.doc_id: 3}))
    for year, plan in zip(YEARS, ("Team", "Enterprise", "Starter", "Team"), strict=True):
        text = (
            f"What did the {plan} plan cost per user per month in {year}?"
            if year % 2
            else f"Wat kostte het {plan}-abonnement per gebruiker per maand in {year}?"
        )
        json_id, md_id = price_list_ids(year)
        out.append(
            Q(f"lg-period-price-{plan.lower()}-{year}", ["period"], text, {json_id: 3, md_id: 3})
        )
    return out


def file_type_questions(world: World) -> list[Q]:
    out: list[Q] = []
    for year in (2025, 2026):
        for c in CUSTOMERS:
            r = world.reviews[(c.index, year, 1)]
            text = (
                f"Hoeveel extra trainingsdagen zijn er volgens het Word-document van de "
                f"accountreview met {c.name} van juni {year} afgesproken?"
                if c.lang == "nl" and year == 2025
                else f"According to the Word version of the account review with {c.name} from "
                f"June {year}, how many extra training days were agreed?"
            )
            out.append(
                Q(
                    f"lg-type-docx-review-{c.slug}-{year}",
                    ["file-type", "period"],
                    text,
                    {r.doc_id: 3},
                )
            )
    for year, fmt in ((2023, "json"), (2024, "md"), (2025, "json"), (2026, "md")):
        json_id, md_id = price_list_ids(year)
        if fmt == "json":
            text = f"In the JSON price list for {year}, what does a training day cost?"
            rel = {json_id: 3}
        else:
            text = (
                f"What does the Markdown price list of {year} say about paying a year in advance?"
            )
            rel = {md_id: 3}
        out.append(Q(f"lg-type-{fmt}-prices-{year}", ["file-type", "period"], text, rel))
    for year, quarter, fmt in (
        (2025, 2, "json"),
        (2025, 4, "html"),
        (2026, 1, "html"),
        (2026, 3, "json"),
    ):
        rep = world.reports[(year, quarter)]
        if fmt == "json":
            text = (
                f"In the JSON service report for Q{quarter} {year}, how many priority 1 "
                "incidents were there?"
            )
            rel = {str(rep.json_id): 3}
        else:
            text = (
                f"According to the HTML service report of Q{quarter} {year}, how many announced "
                "maintenance windows were there?"
            )
            rel = {rep.html_id: 3}
        out.append(Q(f"lg-type-{fmt}-report-{year}-q{quarter}", ["file-type", "period"], text, rel))
    # An HTML ticket export next to a text or Markdown ticket of the same customer and code.
    found = 0
    for t in world.tickets:
        if t.ext != "html":
            continue
        same = [u for u in world.tickets if u.customer is t.customer and u.code == t.code]
        if len([u for u in same if u.ext == "html"]) != 1 or len(same) < 2:
            continue
        text = (
            f"In the HTML ticket export from {t.customer.name} about error {t.code}, what was "
            "the fix?"
        )
        out.append(
            Q(f"lg-type-html-{t.number.lower()}", ["file-type", "exact-term"], text, {t.doc_id: 3})
        )
        found += 1
        if found == 4:
            break
    # Several relevant documents of the named type, each next to a same-content document of
    # another type, so Recall@10 shows a change when one of them drops in the ranking.
    for year in (2025, 2026):
        json_ids = [
            rep.json_id
            for (y, _), rep in sorted(world.reports.items())
            if y == year and rep.json_id
        ]
        text = (
            f"Give me the JSON versions of all service reports from {year}: how many priority 1 "
            "incidents does each list?"
        )
        out.append(
            Q(
                f"lg-type-json-reports-{year}",
                ["file-type", "period"],
                text,
                {doc_id: 3 for doc_id in json_ids},
            )
        )
    for year in (2025, 2026):
        text = (
            "Welke afspraken over extra trainingsdagen staan in de Word-versies van de "
            "accountreviews van juni 2025?"
            if year == 2025
            else "Which agreements about extra training days are in the Word versions of the "
            "account reviews from June 2026?"
        )
        out.append(
            Q(
                f"lg-type-docx-reviews-{year}",
                ["file-type", "period"],
                text,
                {world.reviews[(c.index, year, 1)].doc_id: 3 for c in CUSTOMERS},
            )
        )
    return out


def multi_chunk_questions(world: World) -> list[Q]:
    out: list[Q] = []
    for c in CUSTOMERS:
        for term in (0, 1):
            k = world.contracts[(c.index, term)]
            if c.lang == "nl" and term == 1:
                text = (
                    f"Hoeveel mogen de prijzen per jaar stijgen in het verlengde contract met "
                    f"{c.name}, en tot welk bedrag is Kestrelbrook aansprakelijk?"
                )
            else:
                which = "renewed" if term else "original"
                text = (
                    f"In the {which} contract with {c.name}, how much may prices rise each year, "
                    "and up to what amount is Kestrelbrook liable?"
                )
            out.append(
                Q(
                    f"lg-span-contract-{c.slug}-{'renewal' if term else 'original'}",
                    ["multi-chunk"],
                    text,
                    {k.doc_id: 3, k.summary_id: 2},
                    span=[k.indexation_anchor(), k.liability_anchor()],
                )
            )
    for c in CUSTOMERS:
        for year in (YEARS[c.index % 4], YEARS[(c.index + 2) % 4]):
            r = world.reviews[(c.index, year, 2)]
            text = (
                f"Welke servicecredit is in de accountreview met {c.name} van december {year} "
                "afgesproken, en wanneer is de planningsworkshop?"
                if c.lang == "nl"
                else f"Which service credit was agreed in the account review with {c.name} at the "
                f"end of {year}, and when is the planning workshop?"
            )
            out.append(
                Q(
                    f"lg-span-review-{c.slug}-{year}-h2",
                    ["multi-chunk", "period"],
                    text,
                    {r.doc_id: 3},
                    span=[r.credit_anchor(), r.workshop_anchor()],
                )
            )
    return out


def follow_up_questions(world: World) -> list[Q]:
    out: list[Q] = []
    for c in CUSTOMERS:
        nl = c.lang == "nl"
        alt = c.index % 2

        def say(dutch: str, english: str, nl: bool = nl) -> str:
            return dutch if nl else english

        # A: the same quarter one year later.
        year, quarter = 2023 + c.index % 3, 1 + c.index % 4
        nxt = world.invoices[(c.index, (year + 1 - 2023) * 4 + quarter - 1)]
        out.append(
            Q(
                f"lg-follow-invoice-{c.slug}-{year + 1}-q{quarter}",
                ["follow-up", "period"],
                say(
                    ("En hetzelfde kwartaal een jaar later?", "En een jaar daarna?")[alt],
                    ("And the same quarter a year later?", "And one year after that?")[alt],
                ),
                _with_reminder(world, nxt),
                history=[
                    say(
                        f"Welk Rotawick-abonnement heeft {c.name}?",
                        f"Which Rotawick plan does {c.name} have?",
                    ),
                    say(
                        f"Wat hebben ze betaald voor Q{quarter} {year}?",
                        f"What did they pay for Q{quarter} {year}?",
                    ),
                ],
                standalone=say(
                    f"Wat heeft {c.name} betaald voor Q{quarter} {year + 1}, inclusief btw?",
                    f"What did {c.name} pay for Q{quarter} {year + 1}, including VAT?",
                ),
            )
        )
        # B: one ticket of a year, named by what went wrong.
        year = YEARS[(c.index + 1) % 4]
        t = next(
            u for u in world.tickets if u.customer is c and u.year == year and u.slot == c.index % 3
        )
        plain = ERRORS[t.code][3 if nl else 2]
        out.append(
            Q(
                f"lg-follow-ticket-{c.slug}-{t.number.lower()}",
                ["follow-up"],
                say(
                    f"Hoe is die opgelost waarbij {plain}?",
                    f"How was the one solved where {plain}?",
                ),
                {t.doc_id: 3},
                history=[
                    say(
                        f"Wie is onze contactpersoon bij {c.name}?",
                        f"Who is our contact at {c.name}?",
                    ),
                    say(
                        f"Welke supportmeldingen hebben ze in {year} gedaan?",
                        f"Which support tickets did they open in {year}?",
                    ),
                ],
                standalone=say(
                    f"Hoe is de supportmelding van {c.name} uit {year} opgelost waarbij {plain}?",
                    f"How was the {year} support ticket of {c.name} solved in which {plain}?",
                ),
            )
        )
        # C: from the original contract to the renewal.
        k = world.contracts[(c.index, 1)]
        out.append(
            Q(
                f"lg-follow-contract-{c.slug}-liability",
                ["follow-up"],
                say(
                    (
                        "En wat is daarin de aansprakelijkheidslimiet?",
                        "En tot welk bedrag zijn we dan aansprakelijk?",
                    )[alt],
                    (
                        "And what is the liability cap in that one?",
                        "And how far does our liability go there?",
                    )[alt],
                ),
                {k.doc_id: 3, k.summary_id: 3},
                history=[
                    say(
                        f"Wat is de opzegtermijn in het oorspronkelijke contract met {c.name}?",
                        f"What is the notice period in the original contract with {c.name}?",
                    ),
                    say(
                        "Is die bij de verlenging veranderd?",
                        "Did that change when the contract was renewed?",
                    ),
                ],
                standalone=say(
                    f"Wat is de aansprakelijkheidslimiet in het verlengde contract met {c.name}?",
                    f"What is the liability cap in the renewed contract with {c.name}?",
                ),
            )
        )
        # D: three turns about one review, then its workshop.
        year = YEARS[(c.index + 3) % 4]
        r = world.reviews[(c.index, year, 2)]
        out.append(
            Q(
                f"lg-follow-review-{c.slug}-{year}-workshop",
                ["follow-up"],
                say(
                    ("Wanneer is de workshop gepland?", "En de workshop, wanneer is die?")[alt],
                    ("When is the workshop planned?", "And when does the workshop take place?")[
                        alt
                    ],
                ),
                {r.doc_id: 3},
                history=[
                    say(
                        f"Hadden we eind {year} een accountreview met {c.name}?",
                        f"Did we have an account review with {c.name} at the end of {year}?",
                    ),
                    say("Wie waren erbij?", "Who attended?"),
                    say("Is er een servicecredit afgesproken?", "Was a service credit agreed?"),
                ],
                standalone=say(
                    f"Wanneer is de planningsworkshop uit de accountreview met {c.name} van "
                    f"eind {year}?",
                    f"When is the planning workshop agreed in the account review with {c.name} "
                    f"at the end of {year}?",
                ),
            )
        )
    return out


def general_questions(world: World) -> list[Q]:
    out: list[Q] = []
    for c in CUSTOMERS:
        rel = {world.contracts[(c.index, 0)].doc_id: 3, world.contracts[(c.index, 1)].doc_id: 3}
        text = (
            f"Waarvoor gebruikt {c.name} Rotawick?" if c.lang == "nl" and c.index % 4 == 0
            else f"What does {c.name} use Rotawick for?"
        )  # fmt: skip
        out.append(Q(f"lg-general-purpose-{c.slug}", ["general"], text, rel))
    for j, code in enumerate(sorted(ERRORS)):
        # A customer with this problem in its tickets, rotating so every customer appears.
        for step in range(len(CUSTOMERS)):
            c = CUSTOMERS[(j + step) % len(CUSTOMERS)]
            hits = [t for t in world.tickets if t.customer is c and t.code == code]
            if hits:
                break
        if not hits:
            raise AssertionError(f"no customer has a ticket with {code}")
        nl = c.lang == "nl" and j % 2 == 0
        plain = ERRORS[code][3 if nl else 2]
        text = (
            f"Hoe is het opgelost toen bij {c.name} {plain}?"
            if nl
            else f"How was it solved when {plain} at {c.name}?"
        )
        out.append(
            Q(
                f"lg-general-problem-{code.lower()}-{c.slug}",
                ["general"],
                text,
                {t.doc_id: 3 for t in hits},
            )
        )
    for c in CUSTOMERS:
        old, new = world.contracts[(c.index, 0)], world.contracts[(c.index, 1)]
        same = old.p1_hours == new.p1_hours
        rel = {
            new.doc_id: 3,
            new.summary_id: 3,
            old.doc_id: 2 if same else 1,
            old.summary_id: 2 if same else 1,
        }
        text = (
            f"Hoe snel moet Kestrelbrook reageren op een spoedstoring bij {c.name}?"
            if c.lang == "nl" and c.index % 4 != 0
            else f"How quickly must Kestrelbrook respond to an urgent incident at {c.name}?"
        )
        out.append(Q(f"lg-general-response-{c.slug}", ["general"], text, rel))
    for slug in ("brackenfold", "duinwijk", "marrowgate", "quillfen"):
        c = next(x for x in CUSTOMERS if x.slug == slug)
        late: dict[str, int] = {}
        for ci, qi in sorted(world.late):
            if ci == c.index:
                inv = world.invoices[(ci, qi)]
                late[inv.reminder_id] = 3
                late[inv.doc_id] = 2
        text = (
            f"Welke facturen van {c.name} zijn te laat betaald?"
            if c.lang == "nl"
            else f"Which invoices of {c.name} were paid late?"
        )
        out.append(Q(f"lg-general-late-{c.slug}", ["general"], text, late))
    return out


def build_questions(world: World | None = None) -> list[Q]:
    """Every question, grouped by kind."""
    world = world or build_world()
    questions = (
        general_questions(world)
        + exact_term_questions(world)
        + follow_up_questions(world)
        + multi_chunk_questions(world)
        + period_questions(world)
        + file_type_questions(world)
    )
    ids = [q.id for q in questions]
    texts = [(*q.history, q.question) for q in questions]
    if len(set(ids)) != len(ids) or len(set(texts)) != len(texts):
        raise AssertionError("duplicate question ids or texts")
    return questions


# --- Files -----------------------------------------------------------------------------------

_PLAIN_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9./-]*$")


def _yaml_str(text: str) -> str:
    """A double-quoted YAML scalar (JSON strings are valid YAML)."""
    return json.dumps(text, ensure_ascii=False)


def render_questions(questions: Sequence[Q]) -> str:
    """The question set as YAML in the format ``tools/eval_retrieval.py`` reads."""
    lines = [
        "# Large retrieval evaluation set of the filesystem agent (eval_retrieval.py --set large).",
        "#",
        "# GENERATED by eval/retrieval/large/generate_corpus.py: do not edit by hand. Change the",
        "# generator and run it with --write-set. Format: docs/operations/evaluation.md.",
        "#",
        "# Synthetic: an invented supplier (Kestrelbrook Software), invented customers, and",
        "# *.example.test addresses. The corpus is not committed: the generator writes it, and",
        "# manifest.json holds its checksums. In file-type questions only the named file type is",
        "# relevant; the same content in another file type is a distractor.",
        "agent: filesystem",
        "questions:",
    ]
    for q in questions:
        lines.append(f"  - id: {q.id}")
        lines.append(f"    kinds: [{', '.join(q.kinds)}]")
        if q.history:
            lines.append("    history:")
            lines += [f"      - {_yaml_str(h)}" for h in q.history]
        lines.append(f"    question: {_yaml_str(q.question)}")
        if q.standalone:
            lines.append(f"    standalone: {_yaml_str(q.standalone)}")
        lines.append("    relevant:")
        for doc, grade in q.relevant.items():
            if not _PLAIN_KEY.match(doc):
                raise AssertionError(f"document id needs quoting: {doc}")
            lines.append(f"      {doc}: {grade}")
        if q.span:
            lines.append("    span:")
            lines += [f"      - {_yaml_str(s)}" for s in q.span]
        lines.append("")
    return "\n".join(lines)


def render_manifest(docs: Sequence[Doc]) -> str:
    """The committed manifest: one line per document, so a change reads well in a diff."""
    entries = [
        json.dumps(
            {
                "id": d.id,
                "type": d.type,
                "lang": d.lang,
                "date": d.day.isoformat(),
                "sha256": d.sha256,
            },
            ensure_ascii=False,
        )
        for d in docs
    ]
    head = (
        "{\n"
        f'  "format": {MANIFEST_FORMAT},\n'
        '  "generator": "eval/retrieval/large/generate_corpus.py",\n'
        f'  "seed": {SEED},\n'
        f'  "count": {len(docs)},\n'
        '  "documents": [\n'
    )
    return head + ",\n".join(f"    {e}" for e in entries) + "\n  ]\n}\n"


def load_manifest(path: Path = MANIFEST_PATH) -> dict[str, str]:
    """Document id -> SHA-256 from a manifest file."""
    data: Any = json.loads(path.read_text(encoding="utf-8"))
    return {str(d["id"]): str(d["sha256"]) for d in data["documents"]}


def write_corpus(docs: Sequence[Doc], out: Path) -> None:
    """Write every document below ``out`` and set its modification time to the document date."""
    for d in docs:
        target = out.joinpath(*d.id.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(d.data)
        stamp = datetime(d.day.year, d.day.month, d.day.day, 12, tzinfo=UTC).timestamp()
        os.utime(target, (stamp, stamp))


def foreign_files(docs: Sequence[Doc], out: Path) -> list[str]:
    """Files under ``out`` that are not part of the corpus (an agent would index them too)."""
    if not out.exists():
        return []
    known = {d.id for d in docs}
    return sorted(
        p.relative_to(out).as_posix()
        for p in out.rglob("*")
        if p.is_file() and p.relative_to(out).as_posix() not in known
    )


def verify(out: Path, manifest: dict[str, str]) -> list[str]:
    """Differences between the files under ``out`` and the manifest."""
    problems = []
    for doc_id, digest in sorted(manifest.items()):
        path = out.joinpath(*doc_id.split("/"))
        if not path.is_file():
            problems.append(f"missing: {doc_id}")
        elif hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            problems.append(f"checksum differs: {doc_id}")
    return problems


def committed_differences(docs: Sequence[Doc], questions: Sequence[Q]) -> list[str]:
    """Committed files (manifest, questions) that do not match the generator."""
    out = []
    for path, content in (
        (MANIFEST_PATH, render_manifest(docs)),
        (QUESTIONS_PATH, render_questions(questions)),
    ):
        try:
            current = path.read_text(encoding="utf-8")
        except OSError:
            current = ""
        if current != content:
            out.append(str(path.relative_to(HERE.parents[2])))
    return out


def main(argv: list[str] | None = None, emit: Callable[[str], None] = print) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT,
        help="folder for the corpus (default: eval/retrieval/large/filesystem/corpus, which git "
        "ignores)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="only check that the committed manifest and questions match this generator",
    )
    mode.add_argument(
        "--write-set",
        action="store_true",
        help="rewrite the committed manifest.json and questions.yaml from this generator",
    )
    args = parser.parse_args(argv)

    world = build_world()
    docs = build_corpus(world)
    questions = build_questions(world)
    if args.write_set:
        MANIFEST_PATH.write_bytes(render_manifest(docs).encode("utf-8"))
        QUESTIONS_PATH.write_bytes(render_questions(questions).encode("utf-8"))
        emit(f"Wrote the manifest ({len(docs)} documents) and {len(questions)} questions.")
        return 0
    stale = committed_differences(docs, questions)
    if args.check:
        if stale:
            emit("Out of date (run with --write-set): " + ", ".join(stale))
            return 1
        emit(f"Manifest ({len(docs)} documents) and {len(questions)} questions are current.")
        return 0

    out: Path = args.out
    extra = foreign_files(docs, out)
    if extra:
        emit(
            f"ERROR: {out} holds {len(extra)} file(s) that are not part of the corpus "
            f"(first: {extra[0]}). The agent would index them too; use an empty folder."
        )
        return 2
    write_corpus(docs, out)
    problems = verify(out, load_manifest())
    if problems:
        emit(f"The corpus in {out} does not match the committed manifest ({len(problems)}):")
        for line in problems[:10]:
            emit(f"  {line}")
        return 1
    emit(f"Wrote {len(docs)} documents to {out}; every checksum matches the manifest.")
    if stale:
        emit("Note: committed files differ from the generator: " + ", ".join(stale))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
