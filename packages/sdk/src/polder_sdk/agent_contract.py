"""Contract checks for the agent HTTP API v1 (ADR 0025).

``docs/contracts/agent-api.openapi.yaml`` is the source of truth; this module mirrors the parts a
test can check without an OpenAPI validator, and ``packages/sdk/tests/test_agent_contract.py``
keeps the field lists here and the description in step.

Two layers:

- **Validators** (``validate_health``, ``validate_search_response``, ``validate_ask_response``,
  ``validate_status_response``, ``validate_topics_response``, ``validate_error``, ...) take a
  decoded JSON body and raise :class:`ContractViolation`, naming the offending field, when it
  does not match. ``Document`` values are checked by
  :meth:`polder_sdk.document.Document.from_dict`. An agent uses :func:`is_topic_name` itself, to
  leave out a label it may not send.
- **The suite**, :func:`check_agent_contract`, drives an agent's app through a client (a
  Starlette/FastAPI ``TestClient``, which is an ``httpx.Client``) and checks every route the
  manifest's capabilities promise. Each agent's tests run it against its own app, offline.

Plain functions and ``AssertionError`` subclasses, no pytest: the module imports without test
dependencies. Response values are data from documents; a violation message names fields and
types, never document text.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from typing import Any

import httpx

from polder_sdk.document import Document

__all__ = [
    "AGENT_ID_PATTERN",
    "ASK_RESPONSE_FIELDS",
    "ASK_TOP_K",
    "CONTRACT_VERSION",
    "ERROR_FIELDS",
    "HEALTH_FIELDS",
    "INDEX_OCR_SWITCH_STATES",
    "INDEX_ROOT_FIELDS",
    "INDEX_RUN_FIELDS",
    "INDEX_RUN_PHASES",
    "INDEX_RUN_STATES",
    "RETIRED_ROUTES",
    "ROUTE_CAPABILITIES",
    "SEARCH_HIT_FIELDS",
    "SEARCH_IMAGE_FIELDS",
    "SEARCH_IMAGE_OPTIONAL_FIELDS",
    "SEARCH_TOP_K",
    "SUPPORTED_MAJOR",
    "TOPIC_FIELDS",
    "TOPIC_NAME_MAX",
    "ContractViolation",
    "check_agent_contract",
    "is_topic_name",
    "manifest_capabilities",
    "validate_admin_result",
    "validate_ask_response",
    "validate_error",
    "validate_health",
    "validate_search_hit",
    "validate_search_response",
    "validate_status_response",
    "validate_topics_response",
    "validate_validation_error",
]

#: The contract version this module checks, as in the OpenAPI ``info.version``.
CONTRACT_VERSION = "1.0"
#: The contract major this module checks; the routes carry it (``/v1/``).
SUPPORTED_MAJOR = 1

#: Manifest ``id``, ``Health.agent``: the same rule as ``AGENT_ID_PATTERN`` in the shared types.
AGENT_ID_PATTERN = re.compile(r"^[a-z][a-z0-9-]*$")
_CONTRACT_RE = re.compile(r"^([0-9]+)\.([0-9]+)$")
_MEDIA_ID_RE = re.compile(r"^[a-f0-9]{64}$")
_DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

#: Required keys, in contract order (``required`` lists of the OpenAPI schemas).
HEALTH_FIELDS = ("status", "agent", "version", "contract")
SEARCH_HIT_FIELDS = ("n", "score", "text", "chunk_index", "shard", "document", "images", "extra")
SEARCH_IMAGE_FIELDS = ("media_id",)
ASK_RESPONSE_FIELDS = ("answer", "sources")
INDEX_RUN_FIELDS = (
    "id",
    "state",
    "phase",
    "files_done",
    "files_total",
    "files_failed",
    "started_at",
    "ended_at",
    "error",
)
INDEX_ROOT_FIELDS = ("key", "path")
TOPIC_FIELDS = ("shard", "name", "documents", "latest")
ERROR_FIELDS = ("detail",)
INDEX_RUN_STATES = ("running", "finished", "failed", "interrupted")
INDEX_RUN_PHASES = ("scan", "parse", "classify", "embed")
INDEX_OCR_SWITCH_STATES = ("on", "off", "config_off")
_ADMIN_STATUSES = ("started", "already-running")
#: The optional keys of ``SearchImage``: strings or null, and sizes (integers >= 1) or null.
_IMAGE_OPTIONAL_STRINGS = ("file_name", "mime", "caption", "source_url")
_IMAGE_OPTIONAL_SIZES = ("width", "height")
SEARCH_IMAGE_OPTIONAL_FIELDS = _IMAGE_OPTIONAL_STRINGS + _IMAGE_OPTIONAL_SIZES

#: Inclusive ``top_k`` bounds of ``SearchRequest`` and ``AskRequest``.
SEARCH_TOP_K = (1, 50)
ASK_TOP_K = (1, 20)

#: Longest topic label, in UTF-16 code units: ``AGENT_TOPIC_NAME_MAX`` in the shared types.
TOPIC_NAME_MAX = 60

#: Every v1 operation and the capability that guards it (``x-polder-capability``).
ROUTE_CAPABILITIES: Mapping[tuple[str, str], str] = {
    ("get", "/healthz"): "always",
    ("post", "/v1/search"): "search",
    ("post", "/v1/ask"): "ask",
    ("get", "/v1/media/{media_id}"): "media",
    ("get", "/v1/status"): "index-status",
    ("get", "/v1/topics"): "topics",
    ("post", "/v1/admin/run"): "admin",
    ("post", "/v1/admin/rebuild-index"): "admin",
}

#: The unversioned routes agents served before ``/v1`` (ADR 0025, step 5). No agent serves them
#: any more: each must answer 404, whatever the manifest declares.
RETIRED_ROUTES: tuple[tuple[str, str], ...] = (
    ("POST", "/search"),
    ("POST", "/ask"),
    ("GET", "/job/{job_id}"),
    ("GET", "/media/{media_id}"),
    ("GET", "/status"),
    ("POST", "/api/run"),
    ("POST", "/api/rebuild-index"),
)

#: Sent on every request of the suite: agents accept it and use it for log correlation only.
_REQUEST_ID = "contract-test-0001"
#: A well-formed media id no agent stores (sha256 is never all zeros in practice).
_UNKNOWN_MEDIA_ID = "0" * 64
#: A shard name no agent has: a probe for the shard filter.
_UNKNOWN_SHARD = "contract-test-shard"
_MALFORMED_MEDIA_IDS = ("not-a-media-id", "A" * 64, "0" * 63, "0" * 65, "0" * 64 + "%0A")


class ContractViolation(AssertionError):
    """A response, or a manifest, does not match the agent contract v1."""


# --- small checks ----------------------------------------------------------------------------


def _fail(where: str, message: str) -> ContractViolation:
    return ContractViolation(f"{where}: {message}")


def _object(value: object, where: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _fail(where, f"must be an object, not {type(value).__name__}")
    return value


def _require(value: Mapping[str, Any], fields: Sequence[str], where: str) -> None:
    missing = [key for key in fields if key not in value]
    if missing:
        raise _fail(where, f"missing {', '.join(missing)}")


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return math.isfinite(value)


def _string(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise _fail(where, f"must be a string, not {type(value).__name__}")
    return value


def _optional_string(value: object, where: str) -> None:
    if value is not None and not isinstance(value, str):
        raise _fail(where, f"must be a string or null, not {type(value).__name__}")


def _optional_int(value: object, where: str, minimum: int) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise _fail(where, f"must be an integer >= {minimum} or null")


def _count(value: object, where: str) -> None:
    if not _is_int(value) or value < 0:  # type: ignore[operator]
        raise _fail(where, "must be an integer >= 0")


def _list(value: object, where: str) -> list[Any]:
    if not isinstance(value, list):
        raise _fail(where, f"must be an array, not {type(value).__name__}")
    return value


def _contract_major(value: object, where: str) -> int:
    if not isinstance(value, str) or not _CONTRACT_RE.fullmatch(value):
        raise _fail(where, "must be a MAJOR.MINOR string such as '1.0'")
    return int(value.split(".", 1)[0])


# --- validators ------------------------------------------------------------------------------


def validate_health(body: object) -> Mapping[str, Any]:
    """Check a ``GET /healthz`` body (schema ``Health``); returns it."""
    health = _object(body, "healthz")
    _require(health, HEALTH_FIELDS, "healthz")
    if health["status"] != "ok":
        raise _fail("healthz.status", "must be 'ok'")
    agent = _string(health["agent"], "healthz.agent")
    if not AGENT_ID_PATTERN.fullmatch(agent):
        raise _fail("healthz.agent", f"must match {AGENT_ID_PATTERN.pattern}")
    _string(health["version"], "healthz.version")
    _contract_major(health["contract"], "healthz.contract")
    if "shards" in health:
        for i, shard in enumerate(_list(health["shards"], "healthz.shards")):
            _string(shard, f"healthz.shards[{i}]")
    return health


def _validate_image(value: object, where: str) -> None:
    image = _object(value, where)
    _require(image, SEARCH_IMAGE_FIELDS, where)
    media_id = image["media_id"]
    if not isinstance(media_id, str) or not _MEDIA_ID_RE.fullmatch(media_id):
        raise _fail(f"{where}.media_id", "must be 64 lowercase hex digits")
    for key in _IMAGE_OPTIONAL_STRINGS:
        if key in image:
            _optional_string(image[key], f"{where}.{key}")
    for key in _IMAGE_OPTIONAL_SIZES:
        if key in image:
            _optional_int(image[key], f"{where}.{key}", minimum=1)


def validate_search_hit(value: object, where: str = "hit") -> Document:
    """Check one ``SearchHit``; returns its parsed ``Document``.

    Every key of the contract must be present: ``images`` and ``extra`` may be empty, never
    absent, and the ``document`` must carry every ``Document`` key (``null`` for what the source
    does not record).
    """
    hit = _object(value, where)
    _require(hit, SEARCH_HIT_FIELDS, where)
    if not _is_int(hit["n"]) or hit["n"] < 1:
        raise _fail(f"{where}.n", "must be an integer >= 1")
    if not _is_number(hit["score"]):
        raise _fail(f"{where}.score", "must be a finite number")
    _string(hit["text"], f"{where}.text")
    if not _is_int(hit["chunk_index"]) or hit["chunk_index"] < 0:
        raise _fail(f"{where}.chunk_index", "must be an integer >= 0")
    _string(hit["shard"], f"{where}.shard")
    try:
        document = Document.from_dict(hit["document"])
    except ValueError as exc:
        raise _fail(f"{where}.document", str(exc)) from exc
    for i, image in enumerate(_list(hit["images"], f"{where}.images")):
        _validate_image(image, f"{where}.images[{i}]")
    extra = _object(hit["extra"], f"{where}.extra")
    for key, item in extra.items():
        if not isinstance(key, str):
            raise _fail(f"{where}.extra", "keys must be strings")
        if item is not None and not isinstance(item, str | bool) and not _is_number(item):
            raise _fail(f"{where}.extra.{key}", "must be a string, number, boolean, or null")
    return document


def _validate_hits(value: object, where: str) -> list[Document]:
    hits = _list(value, where)
    documents = []
    previous: float | None = None
    for i, hit in enumerate(hits):
        documents.append(validate_search_hit(hit, f"{where}[{i}]"))
        if hit["n"] != i + 1:
            raise _fail(f"{where}[{i}].n", f"must be {i + 1}: ranks count from 1 in order")
        score = float(hit["score"])
        if previous is not None and score > previous:
            raise _fail(f"{where}[{i}].score", "hits must come best first (score not increasing)")
        previous = score
    return documents


def validate_search_response(body: object) -> list[Document]:
    """Check a ``POST /v1/search`` body (``SearchResponse``); returns the hits' documents.

    Besides the hit shape: ``n`` counts 1, 2, 3, ... in order, and scores never increase (best
    first, higher is better).
    """
    response = _object(body, "search")
    _require(response, ("hits",), "search")
    return _validate_hits(response["hits"], "search.hits")


def validate_ask_response(body: object) -> list[Document]:
    """Check a ``POST /v1/ask`` body (``AskResponse``); returns the sources' documents."""
    response = _object(body, "ask")
    _require(response, ASK_RESPONSE_FIELDS, "ask")
    _string(response["answer"], "ask.answer")
    return _validate_hits(response["sources"], "ask.sources")


def _validate_run(value: object, where: str) -> None:
    run = _object(value, where)
    _require(run, INDEX_RUN_FIELDS, where)
    if not (_is_int(run["id"]) or isinstance(run["id"], str)):
        raise _fail(f"{where}.id", "must be an integer or a string")
    if run["state"] not in INDEX_RUN_STATES:
        raise _fail(f"{where}.state", f"must be one of {', '.join(INDEX_RUN_STATES)}")
    if run["phase"] is not None and run["phase"] not in INDEX_RUN_PHASES:
        raise _fail(f"{where}.phase", f"must be one of {', '.join(INDEX_RUN_PHASES)}, or null")
    _optional_int(run["files_done"], f"{where}.files_done", minimum=0)
    _optional_int(run["files_total"], f"{where}.files_total", minimum=0)
    if not _is_int(run["files_failed"]) or run["files_failed"] < 0:
        raise _fail(f"{where}.files_failed", "must be an integer >= 0")
    if "files_unclassified" in run:
        _count(run["files_unclassified"], f"{where}.files_unclassified")
    _string(run["started_at"], f"{where}.started_at")
    _optional_string(run["ended_at"], f"{where}.ended_at")
    _optional_string(run["error"], f"{where}.error")
    if isinstance(run["error"], str) and len(run["error"]) > 500:
        raise _fail(f"{where}.error", "must be at most 500 characters")


def validate_status_response(body: object) -> Mapping[str, Any]:
    """Check a ``GET /v1/status`` body (``StatusResponse``); returns its ``index`` block."""
    response = _object(body, "status")
    _require(response, ("index",), "status")
    index = _object(response["index"], "status.index")
    _require(index, ("run",), "status.index")
    if index["run"] is not None:
        _validate_run(index["run"], "status.index.run")
    if "roots" in index:
        for i, root in enumerate(_list(index["roots"], "status.index.roots")):
            where = f"status.index.roots[{i}]"
            root_obj = _object(root, where)
            _require(root_obj, INDEX_ROOT_FIELDS, where)
            _string(root_obj["key"], f"{where}.key")
            _string(root_obj["path"], f"{where}.path")
    if "uploads_folder" in index:
        _optional_string(index["uploads_folder"], "status.index.uploads_folder")
    if "files_to_retry" in index:
        _count(index["files_to_retry"], "status.index.files_to_retry")
    if "files_unclassified" in index:
        _count(index["files_unclassified"], "status.index.files_unclassified")
    if "ocr_available" in index and not isinstance(index["ocr_available"], bool):
        raise _fail("status.index.ocr_available", "must be true or false")
    if "ocr_switch" in index and index["ocr_switch"] not in INDEX_OCR_SWITCH_STATES:
        states = ", ".join(INDEX_OCR_SWITCH_STATES)
        raise _fail("status.index.ocr_switch", f"must be one of {states}")
    return index


def is_topic_name(value: object) -> bool:
    """Whether ``value`` may be a topic label: one printable line of at most 60 characters.

    The rule of ``isAgentTopic`` in the shared types: not blank, and no control, format (bidi,
    zero-width), surrogate, private-use, or unassigned character and no line separator, because
    the label ends up inside a sentence in the web app. The length counts UTF-16 code units, as
    JavaScript does.
    """
    if not isinstance(value, str) or not value.strip():
        return False
    if len(value.encode("utf-16-le", "surrogatepass")) // 2 > TOPIC_NAME_MAX:
        return False
    categories = {unicodedata.category(char) for char in value}
    return not any(c.startswith("C") or c in ("Zl", "Zp") for c in categories)


def _topic_name(value: object, where: str) -> None:
    if not is_topic_name(value):
        raise _fail(where, f"must be one printable line of 1 to {TOPIC_NAME_MAX} characters")


def _is_day(value: object) -> bool:
    """A real calendar day as ``YYYY-MM-DD`` (``fromisoformat`` alone accepts other forms)."""
    if not isinstance(value, str) or not _DAY_RE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def validate_topics_response(body: object) -> list[Mapping[str, Any]]:
    """Check a ``GET /v1/topics`` body (``TopicsResponse``); returns the topics.

    As strict as ``isAgentTopic`` in the shared types, and the largest shard comes first.
    """
    response = _object(body, "topics")
    _require(response, ("topics",), "topics")
    topics = []
    previous: int | None = None
    for i, item in enumerate(_list(response["topics"], "topics.topics")):
        where = f"topics.topics[{i}]"
        topic = _object(item, where)
        _require(topic, TOPIC_FIELDS, where)
        if not _string(topic["shard"], f"{where}.shard"):
            raise _fail(f"{where}.shard", "must not be empty")
        _topic_name(topic["name"], f"{where}.name")
        if "names" in topic:
            for name in _object(topic["names"], f"{where}.names").values():
                _topic_name(name, f"{where}.names")
        documents = topic["documents"]
        if not _is_int(documents) or documents < 1:
            raise _fail(f"{where}.documents", "must be an integer >= 1")
        if previous is not None and documents > previous:
            raise _fail(f"{where}.documents", "topics must come largest shard first")
        previous = documents
        if topic["latest"] is not None and not _is_day(topic["latest"]):
            raise _fail(f"{where}.latest", "must be a calendar day as YYYY-MM-DD, or null")
        topics.append(topic)
    return topics


def validate_admin_result(body: object) -> None:
    """Check an admin route's 200 body (``AdminResult``)."""
    result = _object(body, "admin")
    _require(result, ("status",), "admin")
    if result["status"] not in _ADMIN_STATUSES:
        raise _fail("admin.status", f"must be one of {', '.join(_ADMIN_STATUSES)}")
    if "files_to_retry" in result:
        _count(result["files_to_retry"], "admin.files_to_retry")


def validate_error(body: object) -> str:
    """Check an error body (``Error``: ``{"detail": "..."}``); returns the detail."""
    error = _object(body, "error")
    _require(error, ERROR_FIELDS, "error")
    return _string(error["detail"], "error.detail")


def validate_validation_error(body: object) -> None:
    """Check a 422 body (``ValidationError``, FastAPI's request validation error)."""
    error = _object(body, "validation error")
    _require(error, ("detail",), "validation error")
    for i, item in enumerate(_list(error["detail"], "validation error.detail")):
        where = f"validation error.detail[{i}]"
        entry = _object(item, where)
        _require(entry, ("loc", "msg", "type"), where)
        for j, part in enumerate(_list(entry["loc"], f"{where}.loc")):
            if not (isinstance(part, str) or _is_int(part)):
                raise _fail(f"{where}.loc[{j}]", "must be a string or an integer")
        _string(entry["msg"], f"{where}.msg")
        _string(entry["type"], f"{where}.type")


def manifest_capabilities(manifest: Mapping[str, Any]) -> frozenset[str]:
    """Check the fields of a parsed ``agent.yaml`` that the v1 suite relies on.

    ``id`` matches :data:`AGENT_ID_PATTERN`, ``contract`` is ``MAJOR.MINOR`` with the major this
    module checks, and ``capabilities`` is a list that includes ``search``. Returns the
    capabilities. Other manifest fields are not checked here; unknown ones are allowed.
    """
    agent = manifest.get("id")
    if not isinstance(agent, str) or not AGENT_ID_PATTERN.fullmatch(agent):
        raise _fail("manifest.id", f"must match {AGENT_ID_PATTERN.pattern}")
    major = _contract_major(manifest.get("contract"), "manifest.contract")
    if major != SUPPORTED_MAJOR:
        raise _fail("manifest.contract", f"major {major} is not {SUPPORTED_MAJOR}")
    capabilities = manifest.get("capabilities")
    if not isinstance(capabilities, list) or not all(isinstance(c, str) for c in capabilities):
        raise _fail("manifest.capabilities", "must be a list of strings")
    if "search" not in capabilities:
        raise _fail("manifest.capabilities", "must include 'search'")
    return frozenset(capabilities)


# --- the suite -------------------------------------------------------------------------------


def _call(
    client: httpx.Client,
    method: str,
    path: str,
    *,
    json: object = None,
    headers: Mapping[str, str] | None = None,
) -> httpx.Response:
    sent = {"X-Request-ID": _REQUEST_ID, **(headers or {})}
    if json is None:
        return client.request(method, path, headers=sent)
    return client.request(method, path, json=json, headers=sent)


def _expect(response: httpx.Response, status: int, what: str) -> object:
    if response.status_code != status:
        raise _fail(what, f"answered {response.status_code}, expected {status}")
    try:
        return response.json()
    except ValueError as exc:
        raise _fail(what, "body is not JSON") from exc


def _check_top_k(
    client: httpx.Client, path: str, body: Mapping[str, object], bounds: tuple[int, int]
) -> None:
    low, high = bounds
    for top_k in (low - 1, high + 1):
        what = f"POST {path} with top_k={top_k}"
        validate_validation_error(
            _expect(_call(client, "POST", path, json={**body, "top_k": top_k}), 422, what)
        )


def _check_shards(
    client: httpx.Client,
    path: str,
    body: Mapping[str, object],
    shard: str | None,
    validate: Callable[[object], list[Document]],
    shard_of: Callable[[object], list[str]],
) -> None:
    """``null`` and ``[]`` search every shard; a list narrows, and an unknown name matches none."""
    probes: list[list[str] | None] = [None, [], [shard or _UNKNOWN_SHARD]]
    if shard:
        probes.append([_UNKNOWN_SHARD])
    for shards in probes:
        what = f"POST {path} with shards={shards!r}"
        response = _expect(_call(client, "POST", path, json={**body, "shards": shards}), 200, what)
        validate(response)
        if not shards:
            continue
        found = shard_of(response)
        if any(name not in shards for name in found):
            raise _fail(what, f"returned hits from shards outside {shards!r}")
        if shards == [_UNKNOWN_SHARD] and found:
            raise _fail(what, "returned hits for a shard that does not exist")


def _search_shards(response: object) -> list[str]:
    return [str(hit["shard"]) for hit in _object(response, "search")["hits"]]


def _ask_shards(response: object) -> list[str]:
    return [str(hit["shard"]) for hit in _object(response, "ask")["sources"]]


def check_agent_contract(
    client: httpx.Client,
    manifest: Mapping[str, Any],
    *,
    query: str = "contract test query",
    shard: str | None = None,
    expect_hits: bool = False,
    media_id: str | None = None,
    admin_key_configured: bool = False,
) -> list[str]:
    """Run the v1 contract suite against an agent's app; returns the names of the checks run.

    ``client`` is a ``TestClient`` over the agent's FastAPI app (an ``httpx.Client``; enter it
    first when the app needs its lifespan). ``manifest`` is the parsed ``agent.yaml``. The suite
    sends ``X-Request-ID`` on every request and checks:

    - ``GET /healthz``: the shape, and ``agent`` and ``contract`` equal to the manifest's.
    - ``POST /v1/search``: the shape; with ``expect_hits`` at least one hit; ``top_k`` 1 and 50
      accepted and honored, 0 and 51 a 422; a blank or missing ``query`` a 422; ``shards`` as
      ``null`` and ``[]`` accepted (every shard), ``[shard]`` narrowing (every hit's ``shard`` is
      in the list), and an unknown name giving no hits (``shard`` defaults to a name no agent has).
    - per capability: ``POST /v1/ask`` (shape, ``top_k`` 0 and 21 a 422, ``shards``),
      ``GET /v1/media/{id}`` (an unknown and a malformed id give the same 404; with ``media_id``,
      a stored image with immutable caching), ``GET /v1/status``, ``GET /v1/topics``, and
      ``POST /v1/admin/*`` (403 without a configured key, else 401 without the right one; the
      suite never sends the real key). A route whose capability the manifest does not declare
      must answer 404 or 405.
    - the unversioned routes from before v1 (:data:`RETIRED_ROUTES`): each a 404.

    The agent under test runs offline: its search and inference layers are the caller's stubs.
    Raises :class:`ContractViolation` at the first mismatch.
    """
    capabilities = manifest_capabilities(manifest)
    checks: list[str] = ["manifest"]

    health = validate_health(_expect(_call(client, "GET", "/healthz"), 200, "GET /healthz"))
    if health["agent"] != manifest["id"]:
        raise _fail("healthz.agent", "differs from the manifest id")
    if health["contract"] != manifest["contract"]:
        raise _fail("healthz.contract", "differs from the manifest contract")
    checks.append("healthz")

    # Search: shape, bounds, filters.
    found = validate_search_response(
        _expect(_call(client, "POST", "/v1/search", json={"query": query}), 200, "POST /v1/search")
    )
    if expect_hits and not found:
        raise _fail("POST /v1/search", "returned no hits where the caller expected some")
    for top_k in SEARCH_TOP_K:
        body = _expect(
            _call(client, "POST", "/v1/search", json={"query": query, "top_k": top_k}),
            200,
            f"POST /v1/search with top_k={top_k}",
        )
        if len(validate_search_response(body)) > top_k:
            raise _fail("POST /v1/search", f"returned more than top_k={top_k} hits")
    _check_top_k(client, "/v1/search", {"query": query}, SEARCH_TOP_K)
    for bad in ({}, {"query": ""}, {"query": "   "}):
        what = f"POST /v1/search with {bad!r}"
        validate_validation_error(_expect(_call(client, "POST", "/v1/search", json=bad), 422, what))
    _check_shards(
        client, "/v1/search", {"query": query}, shard, validate_search_response, _search_shards
    )
    checks.append("search")

    if "ask" in capabilities:
        validate_ask_response(
            _expect(_call(client, "POST", "/v1/ask", json={"question": query}), 200, "POST /v1/ask")
        )
        _check_top_k(client, "/v1/ask", {"question": query}, ASK_TOP_K)
        validate_validation_error(
            _expect(_call(client, "POST", "/v1/ask", json={}), 422, "POST /v1/ask without question")
        )
        _check_shards(
            client, "/v1/ask", {"question": query}, shard, validate_ask_response, _ask_shards
        )
        checks.append("ask")
    else:
        _check_absent(client, "POST", "/v1/ask", {"question": query})

    if "media" in capabilities:
        unknown = _call(client, "GET", f"/v1/media/{_UNKNOWN_MEDIA_ID}")
        unknown_body = _expect(unknown, 404, "GET /v1/media with an unknown id")
        validate_error(unknown_body)
        for bad_id in _MALFORMED_MEDIA_IDS:
            answer = _expect(_call(client, "GET", f"/v1/media/{bad_id}"), 404, "GET /v1/media")
            if answer != unknown_body:
                raise _fail("GET /v1/media", "a malformed id answers unlike an unknown id")
        if media_id is not None:
            _check_stored_media(client, media_id)
        checks.append("media")
    else:
        _check_absent(client, "GET", f"/v1/media/{_UNKNOWN_MEDIA_ID}", None)

    if "index-status" in capabilities:
        validate_status_response(_expect(_call(client, "GET", "/v1/status"), 200, "GET /v1/status"))
        checks.append("index-status")
    else:
        _check_absent(client, "GET", "/v1/status", None)

    if "topics" in capabilities:
        validate_topics_response(_expect(_call(client, "GET", "/v1/topics"), 200, "GET /v1/topics"))
        checks.append("topics")
    else:
        _check_absent(client, "GET", "/v1/topics", None)

    for path in ("/v1/admin/run", "/v1/admin/rebuild-index"):
        if "admin" not in capabilities:
            _check_absent(client, "POST", path, None)
            continue
        expected = 401 if admin_key_configured else 403
        for headers in ({}, {"X-API-Key": "contract-test-wrong-key"}):
            validate_error(
                _expect(_call(client, "POST", path, headers=headers), expected, f"POST {path}")
            )
    if "admin" in capabilities:
        checks.append("admin")

    _check_retired(client, query)
    checks.append("retired-routes")
    return checks


def _check_stored_media(client: httpx.Client, media_id: str) -> None:
    response = _call(client, "GET", f"/v1/media/{media_id}")
    if response.status_code != 200:
        raise _fail("GET /v1/media", f"a stored image answered {response.status_code}")
    if not response.headers.get("content-type", "").startswith("image/"):
        raise _fail("GET /v1/media", "a stored image is not served as image/*")
    if response.headers.get("etag") != media_id:
        raise _fail("GET /v1/media", "the ETag is not the media id")
    if response.headers.get("cache-control") != "public, max-age=31536000, immutable":
        raise _fail("GET /v1/media", "the Cache-Control header is not immutable for a year")
    if response.headers.get("x-content-type-options") != "nosniff":
        raise _fail("GET /v1/media", "X-Content-Type-Options is not nosniff")


def _check_retired(client: httpx.Client, query: str) -> None:
    for method, template in RETIRED_ROUTES:
        path = template.format(job_id="contract-test", media_id=_UNKNOWN_MEDIA_ID)
        body = {"query": query, "question": query} if method == "POST" else None
        # PATCH as well: a route that is still there answers it with a 405, while its own method
        # gives a 404 for an id it does not know.
        for sent, payload in ((method, body), ("PATCH", None)):
            status = _call(client, sent, path, json=payload).status_code
            if status != 404:
                raise _fail(
                    f"{method} {template}",
                    f"{sent} answered {status}, expected 404: the unversioned routes are removed",
                )


def _check_absent(client: httpx.Client, method: str, path: str, json: object) -> None:
    status = _call(client, method, path, json=json).status_code
    if status not in (404, 405):
        raise _fail(f"{method} {path}", f"answered {status} without its capability in the manifest")
