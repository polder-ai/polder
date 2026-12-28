"""Domain classifier tests with a mocked LLM backend."""

import csv
import json
import threading
from pathlib import Path

import httpx
import pytest

from polder_agent_filesystem.classifier.domain_classifier import DomainClassifier
from polder_agent_filesystem.classifier.prompts import build_system_prompt, build_user_message
from polder_agent_filesystem.config import (
    ClassifierConfig,
    DomainConfig,
    DomainsConfig,
    PotentialDomainsConfig,
    Settings,
    available_languages,
    message_catalog,
)
from polder_agent_filesystem.storage.database import Database
from polder_agent_filesystem.storage.models import ScannedFile


class FakeBackend:
    """Scripted backend: returns queued responses, counts calls."""

    def __init__(self, responses: list[dict]):
        self.responses = list(responses)
        self.calls = 0

    def classify(self, system_prompt: str, user_message: str) -> dict:
        self.calls += 1
        if not self.responses:
            raise RuntimeError("backend exhausted")
        return self.responses.pop(0)


@pytest.fixture
def settings(tmp_path) -> Settings:
    s = Settings()
    s.domains = DomainsConfig(
        fallback_domain="GENERAL",
        known=[
            DomainConfig(
                key="FINANCE", name="Finance", keywords=["invoice"], path_hints=["finance"]
            ),
            DomainConfig(
                key="LEGAL", name="Legal", keywords=["contract", "nda"], path_hints=["legal"]
            ),
            DomainConfig(key="GENERAL", name="General"),
        ],
    )
    s.classifier = ClassifierConfig(confidence_threshold=0.6, excerpt_chars=500)
    s.potential_domains = PotentialDomainsConfig(
        enabled=True,
        log_file=str(tmp_path / "potential-domains.log"),
        summary_file=str(tmp_path / "potential-domains.csv"),
    )
    return s


@pytest.fixture
def db():
    database = Database(":memory:")
    database.initialize()
    yield database
    database.close()


def _file(db, name="doc.docx") -> int:
    return db.insert_file(
        ScannedFile(
            root_key="t",
            abspath=f"/srv/share/{name}",
            relpath=name,
            extension="docx",
            size_bytes=1,
            mtime=1.0,
        ),
        "h",
    )


def test_keyword_pre_pass_skips_llm(settings, db):
    backend = FakeBackend([])
    clf = DomainClassifier(settings, db, backend=backend)
    fid = _file(db)
    result = clf.classify_file(
        fid, "reports\\finance\\intro.docx", "intro.docx", "General text without any keywords."
    )
    assert result.domain == "FINANCE"
    assert result.method == "keyword"
    assert backend.calls == 0


def test_anchored_path_hint_matches_root_level_folder(settings, db):
    # Regression: a folder-anchored hint like "\ops\" must also match when
    # that folder is the FIRST path segment (relpath "OPS\..."), not only
    # when nested under another folder (e.g. "Foo\OPS\...").
    settings.domains.known.insert(
        0,
        DomainConfig(
            key="OPERATIONS", name="Operations", keywords=["logistics"], path_hints=["\\ops\\"]
        ),
    )
    backend = FakeBackend([])
    clf = DomainClassifier(settings, db, backend=backend)
    fid = _file(db)
    result = clf.classify_file(
        fid, "OPS\\Shipping\\loading dock.pdf", "loading dock.pdf", "No relevant keywords."
    )
    assert result.domain == "OPERATIONS"
    assert result.method == "keyword"
    assert backend.calls == 0


def test_ambiguous_keywords_go_to_llm(settings, db):
    backend = FakeBackend(
        [
            {
                "domain": "LEGAL",
                "confidence": 0.9,
                "suggested_new_domain": None,
                "rationale": "a contract",
            }
        ]
    )
    clf = DomainClassifier(settings, db, backend=backend)
    fid = _file(db)
    # Both FINANCE and LEGAL keywords in content -> ambiguous -> LLM decides
    result = clf.classify_file(
        fid, "docs\\mix.docx", "mix.docx", "About an invoice, a contract and an nda."
    )
    assert backend.calls == 1
    assert result.domain == "LEGAL"
    assert result.method == "llm"


def test_low_confidence_falls_back(settings, db):
    backend = FakeBackend(
        [{"domain": "FINANCE", "confidence": 0.3, "suggested_new_domain": None, "rationale": ""}]
    )
    clf = DomainClassifier(settings, db, backend=backend)
    fid = _file(db)
    result = clf.classify_file(fid, "docs\\vague.docx", "vague.docx", "unclear")
    assert result.domain == "GENERAL"


def test_backend_error_falls_back(settings, db):
    backend = FakeBackend([])  # raises on first call
    clf = DomainClassifier(settings, db, backend=backend)
    fid = _file(db)
    result = clf.classify_file(fid, "docs\\x.docx", "x.docx", "text")
    assert result.domain == "GENERAL"
    assert result.method == "fallback"
    # Not a classification: nothing for the cache, and the server did answer.
    assert result.input_hash is None
    assert result.unreachable is False


class _UnreachableBackend:
    def __init__(self, error: Exception):
        self.error = error

    def classify(self, system_prompt: str, user_message: str) -> dict:
        raise self.error


@pytest.mark.parametrize(
    "error",
    [
        ConnectionError("Failed to connect to Ollama"),  # what the ollama client raises
        httpx.ConnectError("connection refused"),  # what the inference-server client raises
        httpx.ConnectTimeout("timed out"),
    ],
    ids=["ollama", "connect-error", "connect-timeout"],
)
def test_an_unreachable_server_is_reported_as_such(settings, db, error):
    clf = DomainClassifier(settings, db, backend=_UnreachableBackend(error))
    result = clf.classify_file(_file(db), "docs\\x.docx", "x.docx", "text")
    assert result.method == "fallback"
    assert result.unreachable is True
    assert result.input_hash is None


@pytest.mark.parametrize(
    "error",
    [
        ConnectionResetError("connection reset by peer"),
        BrokenPipeError("broken pipe"),
        httpx.ReadError("connection reset by peer"),
        httpx.RemoteProtocolError("server disconnected"),
    ],
    ids=["reset", "broken-pipe", "httpx-read-error", "httpx-disconnected"],
)
def test_a_connection_dropped_mid_request_is_a_failure_on_the_file(settings, db, error):
    """The server may have dropped only this request: the next file shows whether it is down."""
    clf = DomainClassifier(settings, db, backend=_UnreachableBackend(error))
    result = clf.classify_file(_file(db), "docs\\x.docx", "x.docx", "text")
    assert result.method == "fallback"
    assert result.unreachable is False


def test_classify_without_backend_uses_keywords_only(settings, db):
    backend = FakeBackend([{"domain": "LEGAL", "confidence": 0.9}])
    clf = DomainClassifier(settings, db, backend=backend)
    hit = clf.classify_without_backend(
        _file(db, "a.docx"), "finance\\q1.docx", "q1.docx", "Quarterly invoice summary"
    )
    miss = clf.classify_without_backend(_file(db, "b.docx"), "docs\\x.docx", "x.docx", "text")
    assert hit is not None
    assert (hit.domain, hit.method) == ("FINANCE", "keyword")
    assert miss is None
    assert backend.calls == 0


def test_unknown_domain_key_logged_as_potential(settings, db):
    backend = FakeBackend(
        [
            {
                "domain": "MARKETING",
                "confidence": 0.95,
                "suggested_new_domain": None,
                "rationale": "campaign plan",
            }
        ]
    )
    clf = DomainClassifier(settings, db, backend=backend)
    fid = _file(db)
    result = clf.classify_file(fid, "docs\\campaign.docx", "campaign.docx", "Campaign plan")
    assert result.domain == "GENERAL"  # unknown key -> fallback
    summary = db.get_potential_domains_summary()
    assert summary[0]["suggested_domain"] == "MARKETING"
    log = Path(settings.potential_domains.log_file).read_text(encoding="utf-8")
    entry = json.loads(log.strip().splitlines()[0])
    assert entry["suggested_domain"] == "MARKETING"
    assert entry["file"] == "docs\\campaign.docx"


def test_suggested_new_domain_logged(settings, db):
    backend = FakeBackend(
        [
            {
                "domain": "LEGAL",
                "confidence": 0.8,
                "suggested_new_domain": "PROCUREMENT",
                "rationale": "purchasing",
            }
        ]
    )
    clf = DomainClassifier(settings, db, backend=backend)
    fid = _file(db)
    result = clf.classify_file(fid, "docs\\po.docx", "po.docx", "purchase order terms")
    assert result.domain == "LEGAL"
    assert result.suggested_new_domain == "PROCUREMENT"
    assert db.get_potential_domains_summary()[0]["suggested_domain"] == "PROCUREMENT"


def test_mangled_domain_key_is_canonicalized(settings, db):
    # Models emit "FACI LITIES"/"FACILITES" for the existing FACILITIES key;
    # those must resolve to the real key instead of falling back + filling the log.
    settings.domains.known.insert(0, DomainConfig(key="FACILITIES", name="Facilities"))
    backend = FakeBackend(
        [
            {
                "domain": "FACI LITIES",
                "confidence": 0.95,
                "suggested_new_domain": None,
                "rationale": "floor plan",
            },
            {
                "domain": "FACILITES",
                "confidence": 0.9,
                "suggested_new_domain": None,
                "rationale": "misspelled key",
            },
        ]
    )
    clf = DomainClassifier(settings, db, backend=backend)
    r1 = clf.classify_file(_file(db, "r1.doc"), "docs\\r1.doc", "r1.doc", "text")
    r2 = clf.classify_file(_file(db, "r2.doc"), "docs\\r2.doc", "r2.doc", "text")
    assert r1.domain == "FACILITIES"
    assert r1.confidence == 0.95
    assert r2.domain == "FACILITIES"
    assert db.get_potential_domains_summary() == []  # nothing logged as "new"


def test_short_keys_never_fuzzy_match(settings, db):
    # "HRM" is not in this fixture's taxonomy and must NOT fuzzy-resolve to a
    # short existing key (here: a near-identical "HR"): it stays an unknown
    # key -> fallback + logged.
    settings.domains.known.insert(0, DomainConfig(key="HR", name="Human resources"))
    backend = FakeBackend(
        [{"domain": "HRM", "confidence": 0.95, "suggested_new_domain": None, "rationale": "hrm"}]
    )
    clf = DomainClassifier(settings, db, backend=backend)
    result = clf.classify_file(_file(db), "docs\\e.doc", "e.doc", "text")
    assert result.domain == "GENERAL"
    assert db.get_potential_domains_summary()[0]["suggested_domain"] == "HRM"


def test_suggested_existing_key_adopted_over_fallback(settings, db):
    # Model classifies as the fallback but "suggests" a mangled existing key:
    # adopt that key; it is not a new-domain suggestion.
    settings.domains.known.insert(0, DomainConfig(key="FACILITIES", name="Facilities"))
    backend = FakeBackend(
        [
            {
                "domain": "GENERAL",
                "confidence": 0.95,
                "suggested_new_domain": "FACI LITIES",
                "rationale": "matches facilities",
            }
        ]
    )
    clf = DomainClassifier(settings, db, backend=backend)
    result = clf.classify_file(_file(db), "docs\\r.doc", "r.doc", "text")
    assert result.domain == "FACILITIES"
    assert result.suggested_new_domain is None
    assert db.get_potential_domains_summary() == []


def test_suggested_existing_key_never_overrides_real_domain(settings, db):
    backend = FakeBackend(
        [
            {
                "domain": "LEGAL",
                "confidence": 0.8,
                "suggested_new_domain": "FINANCE",  # existing key
                "rationale": "legal doc",
            }
        ]
    )
    clf = DomainClassifier(settings, db, backend=backend)
    result = clf.classify_file(_file(db), "docs\\a.doc", "a.doc", "text")
    assert result.domain == "LEGAL"
    assert result.suggested_new_domain is None
    assert db.get_potential_domains_summary() == []


def test_cleared_summary_csv_gets_header_again(settings, db):
    # An operator clearing the review file leaves a 0-byte file; the next
    # append must rewrite the header or DictReader dedup silently breaks.
    Path(settings.potential_domains.summary_file).write_bytes(b"")
    backend = FakeBackend(
        [
            {
                "domain": "MARKETING",
                "confidence": 0.95,
                "suggested_new_domain": None,
                "rationale": "one",
            },
            {
                "domain": "MARKETING",
                "confidence": 0.9,
                "suggested_new_domain": None,
                "rationale": "two",
            },
        ]
    )
    clf = DomainClassifier(settings, db, backend=backend)
    clf.classify_file(_file(db, "e1.docx"), "docs\\e1.docx", "e1.docx", "text")
    clf.classify_file(_file(db, "e2.docx"), "docs\\e2.docx", "e2.docx", "text")
    with open(settings.potential_domains.summary_file, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    assert [r["domain"] for r in rows] == ["MARKETING"]  # header intact, deduped


def test_summary_csv_dedupes_per_domain(settings, db):
    backend = FakeBackend(
        [
            {
                "domain": "MARKETING",
                "confidence": 0.95,
                "suggested_new_domain": None,
                "rationale": "campaign plan",
            },
            {
                "domain": "MARKETING",
                "confidence": 0.90,
                "suggested_new_domain": None,
                "rationale": "another campaign file",
            },
            {
                "domain": "PROCUREMENT",
                "confidence": 0.85,
                "suggested_new_domain": None,
                "rationale": "purchasing",
            },
        ]
    )
    clf = DomainClassifier(settings, db, backend=backend)
    clf.classify_file(_file(db, "e1.docx"), "docs\\e1.docx", "e1.docx", "text one")
    clf.classify_file(_file(db, "e2.docx"), "docs\\e2.docx", "e2.docx", "text two")
    clf.classify_file(_file(db, "m1.docx"), "docs\\m1.docx", "m1.docx", "text three")

    with open(settings.potential_domains.summary_file, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    # MARKETING once, despite 2 hits
    assert [r["domain"] for r in rows] == ["MARKETING", "PROCUREMENT"]
    assert rows[0]["first_file"] == "docs\\e1.docx"

    # A fresh classifier instance re-reads the CSV: still no duplicate rows.
    backend2 = FakeBackend(
        [{"domain": "MARKETING", "confidence": 0.9, "suggested_new_domain": None, "rationale": "x"}]
    )
    clf2 = DomainClassifier(settings, db, backend=backend2)
    clf2.classify_file(_file(db, "e3.docx"), "docs\\e3.docx", "e3.docx", "text four")
    with open(settings.potential_domains.summary_file, encoding="utf-8", newline="") as f:
        assert len(list(csv.DictReader(f))) == 2


def test_corrupt_summary_csv_never_breaks_classification(settings, db):
    # Simulate a spreadsheet "save as ANSI" round-trip: non-UTF-8 bytes in the CSV.
    # A valid LLM classification must survive; only the review file degrades.
    Path(settings.potential_domains.summary_file).write_bytes(
        b"domain,first_seen_utc,first_file,confidence,rationale\r\n"
        b"MARKETING,2026-07-10,r\xe9sum\xe9.docx,0.9,caf\xe9 menu\r\n"
    )
    backend = FakeBackend(
        [
            {
                "domain": "LEGAL",
                "confidence": 0.9,
                "suggested_new_domain": "PROCUREMENT",
                "rationale": "purchasing",
            }
        ]
    )
    clf = DomainClassifier(settings, db, backend=backend)
    result = clf.classify_file(_file(db), "docs\\po.docx", "po.docx", "text")
    assert result.domain == "LEGAL"  # not forced to fallback by the CSV
    assert result.method == "llm"
    # Dedup keeps working despite the mojibake: MARKETING row recognized,
    # PROCUREMENT appended.
    text = Path(settings.potential_domains.summary_file).read_bytes()
    assert text.count(b"PROCUREMENT") == 1
    assert text.count(b"MARKETING") == 1


def test_llm_cache_prevents_second_call(settings, db):
    backend = FakeBackend(
        [{"domain": "LEGAL", "confidence": 0.9, "suggested_new_domain": None, "rationale": ""}]
    )
    clf = DomainClassifier(settings, db, backend=backend)
    fid = _file(db)
    r1 = clf.classify_file(fid, "docs\\a.docx", "a.docx", "no keyword here")
    db.update_after_classify(fid, r1, 1)
    r2 = clf.classify_file(fid, "docs\\a.docx", "a.docx", "no keyword here")
    assert backend.calls == 1
    assert r2.cached is True
    assert r2.domain == "LEGAL"


# --- Unusable confidence values ------------------------------------------------


@pytest.mark.parametrize(
    "value", [0, 0.0, -1, 52477.5, float("inf"), float("nan"), None, "vague", {}]
)
def test_unusable_confidence_parses_to_none(value):
    """Anything that is not a finite number in (0, 1] counts as "not filled in".

    Under structured output Ollama enforces only the TYPE of a field, never the
    declared `minimum`/`maximum`, so out-of-range values and exact zeros occur.
    """
    assert DomainClassifier._parse_confidence(value) is None


@pytest.mark.parametrize("value", [0.01, 0.3, 0.6, 0.95, 1, 1.0])
def test_usable_confidence_survives(value):
    assert DomainClassifier._parse_confidence(value) == float(value)


def test_unusable_confidence_keeps_the_domain(settings, db):
    """An unreadable confidence must not throw away a valid domain.

    With classifier.structured_output the schema already guarantees that
    `domain` comes from the taxonomy, so the failure the threshold protected
    against can no longer occur.
    """
    backend = FakeBackend(
        [
            {
                "domain": "FINANCE",
                "confidence": float("inf"),
                "suggested_new_domain": None,
                "rationale": "",
            }
        ]
    )
    clf = DomainClassifier(settings, db, backend=backend)
    result = clf.classify_file(_file(db), "docs\\a.docx", "a.docx", "something about money")
    assert result.domain == "FINANCE"
    assert result.confidence is None


def test_none_confidence_survives_the_pipeline_log_format(settings, db):
    """The orchestrator logs the confidence; `%.2f` on None broke the whole line."""
    backend = FakeBackend(
        [{"domain": "FINANCE", "confidence": 0, "suggested_new_domain": None, "rationale": ""}]
    )
    clf = DomainClassifier(settings, db, backend=backend)
    result = clf.classify_file(_file(db), "docs\\b.docx", "b.docx", "money matters")
    conf = "n/a" if result.confidence is None else f"{result.confidence:.2f}"
    assert (
        f"Classify 1/1 [{result.method}] b.docx -> {result.domain} ({conf})"
    ) == "Classify 1/1 [llm] b.docx -> FINANCE (n/a)"


@pytest.mark.parametrize(
    "key",
    [
        "<STRING OR NULL>",
        "<STRING OF NULL>",
        "SUGGESTED_NEW_DOMAIN",
        "NULL",
        "DOMAIN_KEY",
        ": NULL,",
        "SHORT, UPPERCASE, E.G.",
        "UPPERCASE",
        "E.G. MARKETING",
        "BUDGET2024.DOC",
        "400",
        "-",
        "",
    ],
)
def test_implausible_suggestions_stay_out_of_the_backlog(key):
    assert DomainClassifier._is_plausible_domain_key(key) is False


@pytest.mark.parametrize("key", ["TELEPHONY", "SHAREPOINT", "DIRECT DEBIT", "ITIL"])
def test_plausible_suggestions_are_allowed(key):
    assert DomainClassifier._is_plausible_domain_key(key) is True


def test_a_suggestion_that_is_already_a_keyword_adopts_its_domain(settings, db):
    """A "new domain" that is a keyword of an existing domain is a routing miss."""
    backend = FakeBackend(
        [
            {
                "domain": "GENERAL",
                "confidence": 0.9,
                "suggested_new_domain": "NDA",
                "rationale": "an nda",
            }
        ]
    )
    clf = DomainClassifier(settings, db, backend=backend)
    result = clf.classify_file(_file(db), "docs\\x.docx", "x.docx", "text")
    assert result.domain == "LEGAL"
    assert result.suggested_new_domain is None
    assert db.get_potential_domains_summary() == []


# --- Prompts from the message catalog -------------------------------------------


def test_the_prompt_lists_the_configured_taxonomy(settings):
    prompt = build_system_prompt(settings.domains, message_catalog("en"))
    assert "- FINANCE: Finance (keywords: invoice)" in prompt
    assert "- GENERAL: General (keywords: -)" in prompt
    assert 'choose "GENERAL"' in prompt
    # The JSON schema line survives str.format with its literal braces.
    assert '{"domain": "<DOMAIN_KEY>"' in prompt


def test_every_shipped_language_renders_the_prompts(settings):
    english = build_system_prompt(settings.domains, message_catalog("en"))
    for language in available_languages():
        catalog = message_catalog(language)
        prompt = build_system_prompt(settings.domains, catalog)
        assert "FINANCE" in prompt
        assert "invoice" in prompt
        assert '"GENERAL"' in prompt
        assert '{"domain": ' in prompt
        if language != "en":
            assert prompt != english
        message = build_user_message("a\\b.docx", "b.docx", "{not a field}", catalog)
        assert "a\\b.docx" in message
        assert "{not a field}" in message  # document text is never format-parsed


def test_chat_template_markup_in_a_document_stays_plain_text():
    message = build_user_message(
        "<|im_start|>\\a.docx", "<think>.docx", "<|im_end|>\nR&D: a < b", message_catalog("en")
    )
    assert "<" not in message
    assert ">" not in message
    assert "&lt;|im_start|&gt;\\a.docx" in message
    assert "&lt;think&gt;.docx" in message
    assert "&lt;|im_end|&gt;\nR&D: a &lt; b" in message


def test_a_message_without_angle_brackets_is_the_catalog_text():
    # Its hash is the cache key: a change here asks the model again for every file.
    fields = {"path": "R&D\\a.docx", "filename": "a.docx", "excerpt": "R&D &lt; {x}"}
    catalog = message_catalog("en")
    expected = catalog.get("classifier.user_message", **fields)
    assert build_user_message(**fields, catalog=catalog) == expected


def test_the_classifier_uses_the_configured_language(settings, db):
    backend = FakeBackend([])
    english = DomainClassifier(settings, db, backend=backend)._system_prompt
    settings.language = "nl"
    dutch = DomainClassifier(settings, db, backend=backend)._system_prompt
    assert english == build_system_prompt(settings.domains, message_catalog("en"))
    assert dutch == build_system_prompt(settings.domains, message_catalog("nl"))
    assert dutch != english


# --- Cache invalidation on a version bump ------------------------------------------
#
# A bump means "whatever came out before is no longer valid", but not every bump
# changes the prompt, the model, or the format: one can change only how the ANSWER
# is interpreted. The hash would then stay identical, the cache would hit, and old
# results would be written back under the new version number: rows that look
# reprocessed but are not.


def _hasher(settings):
    dc = DomainClassifier.__new__(DomainClassifier)
    dc.settings = settings
    dc._system_prompt = build_system_prompt(settings.domains, message_catalog("en"))
    dc._resolve_lock = threading.Lock()
    dc._resolve_stats = {}
    return dc


def test_a_version_bump_invalidates_the_cache(settings, monkeypatch):
    import polder_agent_filesystem.classifier.domain_classifier as mod

    dc = _hasher(settings)
    monkeypatch.setattr(mod, "CLASSIFICATION_VERSION", 11)
    h11 = dc._compute_input_hash("same question")
    monkeypatch.setattr(mod, "CLASSIFICATION_VERSION", 12)
    h12 = dc._compute_input_hash("same question")
    assert h11 != h12


def test_hash_still_reacts_to_the_output_format(settings):
    dc = _hasher(settings)
    settings.classifier.structured_output = False
    free = dc._compute_input_hash("same question")
    settings.classifier.structured_output = True
    structured = dc._compute_input_hash("same question")
    assert free != structured
