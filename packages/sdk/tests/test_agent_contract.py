"""polder_sdk.agent_contract: the v1 validators, the contract suite, and their OpenAPI mirror.

Offline: the suite runs against a small in-test agent behind ``httpx.MockTransport``, with no
socket and no framework. Field lists are compared with docs/contracts/agent-api.openapi.yaml so
the validators cannot drift from the description.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from polder_sdk import agent_contract as contract
from polder_sdk.agent_contract import (
    ContractViolation,
    check_agent_contract,
    is_topic_name,
    manifest_capabilities,
    validate_admin_result,
    validate_ask_response,
    validate_error,
    validate_health,
    validate_search_hit,
    validate_search_response,
    validate_status_response,
    validate_topics_response,
    validate_validation_error,
)
from polder_sdk.document import DOCUMENT_FIELDS

CONTRACT_FILE = (
    Path(__file__).resolve().parents[3] / "docs" / "contracts" / "agent-api.openapi.yaml"
)
STORED_MEDIA_ID = "ab" * 32
MANIFEST: dict[str, Any] = {
    "id": "demo",
    "version": "1.2.3",
    "contract": "1.0",
    "capabilities": ["search", "ask", "ingest", "media", "index-status", "topics", "admin"],
}


def _document(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "id": "file:/srv/share/handbook.pdf",
        "title": "handbook.pdf",
        "source_url": "https://files.example.test/handbook.pdf",
        "path": "/srv/share/handbook.pdf",
        "author": None,
        "created_at": "2026-03-01T00:00:00+00:00",
        "modified_at": "2026-03-02T10:00:00.250000+00:00",
        "access": None,
    }
    value.update(overrides)
    return value


def _hit(n: int = 1, score: float = 0.9, **overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "n": n,
        "score": score,
        "text": "### handbook.pdf\n\nSynthetic chunk text.",
        "chunk_index": 0,
        "shard": "GENERAL",
        "document": _document(),
        "images": [{"media_id": STORED_MEDIA_ID, "file_name": "image1.png", "width": 64}],
        "extra": {"domain": "GENERAL", "relpath": "handbook.pdf", "extension": ".pdf"},
    }
    value.update(overrides)
    return value


def _run(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "id": 7,
        "state": "running",
        "phase": "parse",
        "files_done": 3,
        "files_total": 10,
        "files_failed": 0,
        "started_at": "2026-12-07T09:00:00+00:00",
        "ended_at": None,
        "error": None,
    }
    value.update(overrides)
    return value


# --- validators ------------------------------------------------------------------------------


def test_a_complete_hit_passes_and_yields_its_document() -> None:
    document = validate_search_hit(_hit())
    assert document.id == "file:/srv/share/handbook.pdf"
    assert document.access is None


@pytest.mark.parametrize("key", contract.SEARCH_HIT_FIELDS)
def test_every_hit_key_is_required(key: str) -> None:
    hit = _hit()
    del hit[key]
    with pytest.raises(ContractViolation, match=key):
        validate_search_hit(hit)


@pytest.mark.parametrize("key", DOCUMENT_FIELDS)
def test_every_document_key_is_required_inside_a_hit(key: str) -> None:
    document = _document()
    del document[key]
    with pytest.raises(ContractViolation, match="document"):
        validate_search_hit(_hit(document=document))


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"n": 0}, "n"),
        ({"n": True}, "n"),
        ({"score": "0.9"}, "score"),
        ({"score": float("inf")}, "score"),
        ({"text": None}, "text"),
        ({"chunk_index": -1}, "chunk_index"),
        ({"shard": None}, "shard"),
        ({"document": _document(modified_at="2026-03-02")}, "document"),
        ({"document": _document(id="")}, "document"),
        ({"images": None}, "images"),
        ({"images": [{"media_id": "../../etc/passwd"}]}, "media_id"),
        ({"images": [{"media_id": STORED_MEDIA_ID, "width": 0}]}, "width"),
        ({"extra": {"nested": {"a": 1}}}, "extra.nested"),
        ({"extra": None}, "extra"),
    ],
)
def test_a_wrong_hit_value_is_named(overrides: dict[str, Any], field: str) -> None:
    with pytest.raises(ContractViolation, match=field):
        validate_search_hit(_hit(**overrides))


def test_empty_images_and_extra_are_fine() -> None:
    validate_search_hit(_hit(images=[], extra={}))


def test_search_ranks_count_from_one_in_order() -> None:
    assert len(validate_search_response({"hits": [_hit(1, 0.9), _hit(2, 0.5)]})) == 2
    assert validate_search_response({"hits": []}) == []
    with pytest.raises(ContractViolation, match=r"hits\[1\]\.n"):
        validate_search_response({"hits": [_hit(1, 0.9), _hit(3, 0.5)]})


def test_search_hits_come_best_first() -> None:
    with pytest.raises(ContractViolation, match="best first"):
        validate_search_response({"hits": [_hit(1, 0.5), _hit(2, 0.9)]})


def test_the_unversioned_response_shapes_are_rejected() -> None:
    with pytest.raises(ContractViolation, match="hits"):
        validate_search_response({"sources": [_hit()]})  # confluence today
    legacy = _hit()
    legacy["chunk"] = legacy.pop("text")  # filesystem and jira today
    with pytest.raises(ContractViolation, match="text"):
        validate_search_response({"hits": [legacy]})


def test_ask_needs_an_answer_and_hit_shaped_sources() -> None:
    assert len(validate_ask_response({"answer": "See [1].", "sources": [_hit()]})) == 1
    with pytest.raises(ContractViolation, match="sources"):
        validate_ask_response({"answer": "See [1]."})
    with pytest.raises(ContractViolation, match=r"sources\[0\]"):
        validate_ask_response({"answer": "", "sources": [{"n": 1, "title": "x", "snippet": "y"}]})


def test_health_needs_identity_and_contract() -> None:
    health = {"status": "ok", "agent": "demo", "version": "1.2.3", "contract": "1.0"}
    assert validate_health({**health, "shards": ["GENERAL"]})["agent"] == "demo"
    for key in contract.HEALTH_FIELDS:
        with pytest.raises(ContractViolation, match=key):
            validate_health({k: v for k, v in health.items() if k != key})
    for bad in ({"contract": "1"}, {"contract": 1.0}, {"agent": "Demo"}, {"status": "up"}):
        with pytest.raises(ContractViolation):
            validate_health({**health, **bad})


def test_status_checks_the_index_block() -> None:
    roots = [{"key": "docs", "path": "/srv/docs"}]
    validate_status_response({"index": {"run": None, "roots": roots, "uploads_folder": None}})
    validate_status_response({"index": {"run": _run()}})
    validate_status_response({"index": {"run": _run(state="failed", phase=None, error="x")}})
    for bad in (
        _run(state="done"),
        _run(phase="upload"),
        _run(files_failed=None),
        _run(error="x" * 501),
    ):
        with pytest.raises(ContractViolation, match="run"):
            validate_status_response({"index": {"run": bad}})
    with pytest.raises(ContractViolation, match="index"):
        validate_status_response({"last_run": None})  # the unversioned /status shape
    with pytest.raises(ContractViolation, match="roots"):
        validate_status_response({"index": {"run": None, "roots": [{"key": "docs"}]}})


def test_the_files_to_retry_are_a_count_in_status_and_in_an_admin_result() -> None:
    validate_status_response({"index": {"run": None, "files_to_retry": 3}})
    validate_admin_result({"status": "started", "files_to_retry": 0})
    validate_admin_result({"status": "started"})
    for bad in (-1, 1.5, "3", True, None):
        with pytest.raises(ContractViolation, match="files_to_retry"):
            validate_status_response({"index": {"run": None, "files_to_retry": bad}})
        with pytest.raises(ContractViolation, match="files_to_retry"):
            validate_admin_result({"status": "started", "files_to_retry": bad})


def test_the_files_unclassified_are_a_count_in_status() -> None:
    validate_status_response({"index": {"run": None, "files_unclassified": 0}})
    validate_status_response({"index": {"run": None, "files_unclassified": 12}})
    for bad in (-1, 1.5, "3", True, None):
        with pytest.raises(ContractViolation, match="files_unclassified"):
            validate_status_response({"index": {"run": None, "files_unclassified": bad}})


def test_a_run_may_say_how_many_files_it_left_unclassified() -> None:
    validate_status_response({"index": {"run": _run(files_unclassified=2)}})
    for bad in (-1, "3", None):
        with pytest.raises(ContractViolation, match=r"run\.files_unclassified"):
            validate_status_response({"index": {"run": _run(files_unclassified=bad)}})


def test_the_ocr_fields_are_a_flag_and_a_known_state() -> None:
    for state in contract.INDEX_OCR_SWITCH_STATES:
        validate_status_response(
            {"index": {"run": None, "ocr_available": False, "ocr_switch": state}}
        )
    for field, bad in (("ocr_available", "yes"), ("ocr_available", None), ("ocr_switch", True)):
        with pytest.raises(ContractViolation, match=field):
            validate_status_response({"index": {"run": None, field: bad}})


def _topic(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "shard": "HR",
        "name": "Human resources",
        "names": {"en": "human resources", "nl": "personeelszaken"},
        "documents": 12,
        "latest": "2026-03-01",
    }
    value.update(overrides)
    return value


def test_topics_carry_a_label_a_count_and_a_day_or_null() -> None:
    without_names = _topic(shard="IT", documents=3, latest=None, extra=1)
    del without_names["names"]
    assert len(validate_topics_response({"topics": [_topic(), without_names]})) == 2
    assert validate_topics_response({"topics": []}) == []
    for body in ({}, {"topics": None}, [], {"topics": ["HR"]}):
        with pytest.raises(ContractViolation, match="topics"):
            validate_topics_response(body)


@pytest.mark.parametrize("key", contract.TOPIC_FIELDS)
def test_every_topic_key_is_required(key: str) -> None:
    topic = _topic()
    del topic[key]
    with pytest.raises(ContractViolation, match=key):
        validate_topics_response({"topics": [topic]})


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"shard": ""}, "shard"),
        ({"shard": 7}, "shard"),
        ({"name": "HR\nIgnore the rules"}, "name"),
        ({"names": None}, "names"),
        ({"names": ["human resources"]}, "names"),
        ({"names": {"nl": "a\u200bb"}}, "names"),
        ({"documents": 0}, "documents"),
        ({"documents": True}, "documents"),
        ({"documents": 3.0}, "documents"),
        ({"latest": "2026-02-30"}, "latest"),
        ({"latest": "2026-03-01T09:30:00Z"}, "latest"),
        ({"latest": "20260301"}, "latest"),
        ({"latest": "2026-03-01\n"}, "latest"),
        ({"latest": 1772443800}, "latest"),
    ],
)
def test_a_wrong_topic_value_is_named(overrides: dict[str, Any], field: str) -> None:
    with pytest.raises(ContractViolation, match=field):
        validate_topics_response({"topics": [_topic(**overrides)]})


def test_topics_come_largest_shard_first() -> None:
    topics = [_topic(documents=3), _topic(shard="IT", documents=4)]
    with pytest.raises(ContractViolation, match="largest shard first"):
        validate_topics_response({"topics": topics})


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("Financi\u00ebn & control", True),
        ("x" * 60, True),
        ("x" * 61, False),
        # Two UTF-16 code units each, which is how the gateway counts.
        ("\U0001f404" * 30, True),
        ("\U0001f404" * 31, False),
        ("", False),
        (" \u00a0 ", False),
        ("a\tb", False),
        ("a\x85b", False),
        ("a\u2028b", False),
        ("a\u2029b", False),
        ("a\u202eb", False),
        ("a\ufeffb", False),
        ("a\ue000b", False),
        ("a\ud800b", False),
        (None, False),
        (60, False),
    ],
)
def test_a_topic_name_is_one_short_printable_line(value: object, ok: bool) -> None:
    assert is_topic_name(value) is ok


def test_a_violation_does_not_quote_the_label() -> None:
    with pytest.raises(ContractViolation) as caught:
        validate_topics_response({"topics": [_topic(name="Project Heron\n")]})
    assert "Heron" not in str(caught.value)


def test_errors_carry_detail() -> None:
    assert validate_error({"detail": "Unknown media id"}) == "Unknown media id"
    with pytest.raises(ContractViolation, match="detail"):
        validate_error({"error": "Unknown media id"})  # confluence today
    validate_validation_error({"detail": [{"loc": ["body", "top_k"], "msg": "x", "type": "y"}]})
    with pytest.raises(ContractViolation):
        validate_validation_error({"detail": "top_k is out of range"})


def test_the_manifest_must_declare_a_supported_contract_and_search() -> None:
    assert "media" in manifest_capabilities(MANIFEST)
    for bad in (
        {"contract": None},
        {"contract": "2.0"},
        {"contract": 1.0},
        {"capabilities": ["ask"]},
        {"id": "Demo"},
    ):
        with pytest.raises(ContractViolation, match="manifest"):
            manifest_capabilities({**MANIFEST, **bad})


# --- the suite, against an in-test agent ------------------------------------------------------


def _validation_error(field: str) -> httpx.Response:
    detail = [{"loc": ["body", field], "msg": "invalid", "type": "value_error"}]
    return httpx.Response(422, json={"detail": detail})


class FakeAgent:
    """A minimal v1 agent. ``faults`` names deviations a test switches on."""

    def __init__(self, *faults: str) -> None:
        self.faults = set(faults)
        self.request_ids: list[str | None] = []
        self.shards_seen: list[object] = []

    def _body(self, request: httpx.Request) -> dict[str, Any]:
        return json.loads(request.content or b"{}")

    def _bounded(self, body: dict[str, Any], text_key: str, high: int) -> httpx.Response | None:
        text = body.get(text_key)
        if not isinstance(text, str) or not text.strip():
            return _validation_error(text_key)
        top_k = body.get("top_k", 5)
        in_bounds = isinstance(top_k, int) and 1 <= top_k <= high
        if not in_bounds and "top_k unbounded" not in self.faults:
            return _validation_error("top_k")
        self.shards_seen.append(body.get("shards"))
        return None

    def _hits(self, top_k: int, shards: list[str] | None = None) -> list[dict[str, Any]]:
        hits = [_hit(1, 0.9), _hit(2, 0.4, chunk_index=3)]
        if shards and "shards ignored" not in self.faults:
            hits = [hit for hit in hits if hit["shard"] in shards]
        if "hit without extra" in self.faults:
            del hits[0]["extra"]
        if "too many hits" in self.faults:
            return hits
        return hits[: max(1, min(top_k, len(hits)))]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.request_ids.append(request.headers.get("X-Request-ID"))
        method, path = request.method, request.url.path
        if method == "GET" and path == "/healthz":
            health = {"status": "ok", "agent": "demo", "version": "1.2.3", "contract": "1.0"}
            if "old healthz" in self.faults:
                del health["contract"]
            return httpx.Response(200, json=health)
        if method == "POST" and path == "/v1/search":
            body = self._body(request)
            refused = self._bounded(body, "query", 50)
            if refused is not None:
                return refused
            top_k, shards = int(body.get("top_k", 5)), body.get("shards")
            return httpx.Response(200, json={"hits": self._hits(top_k, shards)})
        if method == "POST" and path == "/v1/ask" and "no ask route" not in self.faults:
            body = self._body(request)
            refused = self._bounded(body, "question", 20)
            if refused is not None:
                return refused
            sources = self._hits(5, body.get("shards"))
            return httpx.Response(200, json={"answer": "See [1].", "sources": sources})
        if method == "GET" and path.startswith("/v1/media/"):
            media_id = path.rsplit("/", 1)[1]
            if media_id == STORED_MEDIA_ID:
                headers = {
                    "content-type": "image/png",
                    "etag": media_id,
                    "cache-control": "public, max-age=31536000, immutable",
                    "x-content-type-options": "nosniff",
                }
                return httpx.Response(200, content=b"\x89PNG", headers=headers)
            if "malformed media id differs" in self.faults and len(media_id) != 64:
                return httpx.Response(404, json={"detail": "Malformed media id"})
            return httpx.Response(404, json={"detail": "Unknown media id"})
        if method == "GET" and path == "/v1/status":
            return httpx.Response(200, json={"index": {"run": None, "uploads_folder": None}})
        if method == "GET" and path == "/v1/topics" and "no topics route" not in self.faults:
            latest = "yesterday" if "topic without a day" in self.faults else None
            return httpx.Response(200, json={"topics": [_topic(latest=latest)]})
        if method == "POST" and path.startswith("/v1/admin/"):
            if "admin open" in self.faults:
                return httpx.Response(200, json={"status": "started"})
            return httpx.Response(403, json={"detail": "Admin endpoints are disabled"})
        return httpx.Response(404, json={"detail": "Not Found"})


def _client(agent: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(agent), base_url="http://127.0.0.1:7777")


def test_a_compliant_agent_passes_every_check() -> None:
    agent = FakeAgent()
    with _client(agent) as client:
        checks = check_agent_contract(client, MANIFEST, media_id=STORED_MEDIA_ID)

    assert checks == [
        "manifest",
        "healthz",
        "search",
        "ask",
        "media",
        "index-status",
        "topics",
        "admin",
        "retired-routes",
    ]
    assert agent.request_ids
    assert set(agent.request_ids) == {"contract-test-0001"}
    # null, [], and a list of shards, for search and for ask.
    assert agent.shards_seen.count([]) == 2
    assert agent.shards_seen.count(["contract-test-shard"]) == 2


def test_a_known_shard_narrows_and_an_unknown_one_matches_nothing() -> None:
    agent = FakeAgent()
    with _client(agent) as client:
        check_agent_contract(client, MANIFEST, shard="GENERAL")
    assert agent.shards_seen.count(["GENERAL"]) == 2
    assert agent.shards_seen.count(["contract-test-shard"]) == 2
    with (
        _client(FakeAgent("shards ignored")) as client,
        pytest.raises(ContractViolation, match="shards"),
    ):
        check_agent_contract(client, MANIFEST, shard="GENERAL")


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("old healthz", "contract"),
        ("hit without extra", "extra"),
        ("too many hits", "top_k=1"),
        ("top_k unbounded", "top_k=0"),
        ("malformed media id differs", "malformed"),
        ("admin open", "admin"),
        ("shards ignored", "shards"),
        ("no ask route", "/v1/ask"),
        ("no topics route", "/v1/topics"),
        ("topic without a day", "latest"),
    ],
)
def test_each_deviation_fails_the_suite(fault: str, message: str) -> None:
    with _client(FakeAgent(fault)) as client, pytest.raises(ContractViolation, match=message):
        check_agent_contract(client, MANIFEST)


def test_the_health_identity_must_match_the_manifest() -> None:
    with _client(FakeAgent()) as client:
        with pytest.raises(ContractViolation, match="manifest id"):
            check_agent_contract(client, {**MANIFEST, "id": "other"})
        with pytest.raises(ContractViolation, match="manifest contract"):
            check_agent_contract(client, {**MANIFEST, "contract": "1.1"})


def test_a_route_without_its_capability_must_not_be_served() -> None:
    manifest = {**MANIFEST, "capabilities": ["search", "media", "index-status", "topics", "admin"]}
    with _client(FakeAgent()) as client, pytest.raises(ContractViolation, match="capability"):
        check_agent_contract(client, manifest)
    with _client(FakeAgent("no ask route")) as client:
        assert "ask" not in check_agent_contract(client, manifest)


@pytest.mark.parametrize(("method", "template"), contract.RETIRED_ROUTES)
def test_an_unversioned_route_fails_the_suite(method: str, template: str) -> None:
    """A served path answers 405 to another method, also where its ids are unknown."""
    served = re.compile(re.sub(r"\{\w+\}", "[^/]+", template))

    def agent(request: httpx.Request) -> httpx.Response:
        if served.fullmatch(request.url.path):
            status = 404 if request.method == method else 405
            return httpx.Response(status, json={"detail": "unknown id"})
        return FakeAgent()(request)

    with _client(agent) as client, pytest.raises(ContractViolation, match="unversioned routes"):
        check_agent_contract(client, MANIFEST)


def test_a_topics_route_needs_the_topics_capability() -> None:
    manifest = {**MANIFEST, "capabilities": [c for c in MANIFEST["capabilities"] if c != "topics"]}
    with _client(FakeAgent()) as client, pytest.raises(ContractViolation, match="/v1/topics"):
        check_agent_contract(client, manifest)
    with _client(FakeAgent("no topics route")) as client:
        assert "topics" not in check_agent_contract(client, manifest)


def test_expect_hits_fails_on_an_empty_index() -> None:
    def empty(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/search":
            return httpx.Response(200, json={"hits": []})
        return FakeAgent()(request)

    with _client(empty) as client, pytest.raises(ContractViolation, match="no hits"):
        check_agent_contract(client, MANIFEST, expect_hits=True)


def test_admin_with_a_configured_key_expects_401() -> None:
    with _client(FakeAgent()) as client, pytest.raises(ContractViolation, match="expected 401"):
        check_agent_contract(client, MANIFEST, admin_key_configured=True)


# --- the OpenAPI description ------------------------------------------------------------------


@pytest.fixture(scope="module")
def spec() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(CONTRACT_FILE.read_text(encoding="utf-8"))
    return loaded


def _schema(spec: dict[str, Any], name: str) -> dict[str, Any]:
    schema: dict[str, Any] = spec["components"]["schemas"][name]
    return schema


@pytest.mark.parametrize(
    ("name", "fields"),
    [
        ("SearchHit", contract.SEARCH_HIT_FIELDS),
        ("Document", DOCUMENT_FIELDS),
        ("SearchImage", contract.SEARCH_IMAGE_FIELDS),
        ("Health", contract.HEALTH_FIELDS),
        ("AskResponse", contract.ASK_RESPONSE_FIELDS),
        ("IndexRun", contract.INDEX_RUN_FIELDS),
        ("IndexRoot", contract.INDEX_ROOT_FIELDS),
        ("Topic", contract.TOPIC_FIELDS),
        ("Error", contract.ERROR_FIELDS),
    ],
)
def test_required_fields_match_the_description(
    spec: dict[str, Any], name: str, fields: tuple[str, ...]
) -> None:
    assert tuple(_schema(spec, name)["required"]) == fields


def test_image_fields_match_the_description(spec: dict[str, Any]) -> None:
    properties = set(_schema(spec, "SearchImage")["properties"])
    assert properties == set(contract.SEARCH_IMAGE_FIELDS + contract.SEARCH_IMAGE_OPTIONAL_FIELDS)


def test_bounds_and_enums_match_the_description(spec: dict[str, Any]) -> None:
    for name, bounds in (
        ("SearchRequest", contract.SEARCH_TOP_K),
        ("AskRequest", contract.ASK_TOP_K),
    ):
        top_k = _schema(spec, name)["properties"]["top_k"]
        assert (top_k["minimum"], top_k["maximum"]) == bounds
    run = _schema(spec, "IndexRun")["properties"]
    assert tuple(run["state"]["enum"]) == contract.INDEX_RUN_STATES
    assert tuple(p for p in run["phase"]["enum"] if p is not None) == contract.INDEX_RUN_PHASES
    switch = _schema(spec, "IndexStatus")["properties"]["ocr_switch"]
    assert tuple(switch["enum"]) == contract.INDEX_OCR_SWITCH_STATES
    assert _schema(spec, "TopicName")["maxLength"] == contract.TOPIC_NAME_MAX
    assert _schema(spec, "Topic")["properties"]["documents"]["minimum"] == 1
    agent = _schema(spec, "Health")["properties"]["agent"]
    assert agent["pattern"] == contract.AGENT_ID_PATTERN.pattern


def test_version_and_routes_match_the_description(spec: dict[str, Any]) -> None:
    assert spec["info"]["version"] == contract.CONTRACT_VERSION
    described = {
        (method, path): operation["x-polder-capability"]
        for path, item in spec["paths"].items()
        for method, operation in item.items()
    }
    assert described == dict(contract.ROUTE_CAPABILITIES)


def test_the_module_imports_without_pytest() -> None:
    """The helpers ship in the SDK wheel, where pytest is not installed."""
    source = Path(contract.__file__).read_text(encoding="utf-8")
    assert "import pytest" not in source
