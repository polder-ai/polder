"""Every committed profile validates against profiles/schema.json (contract v2).

The workspace has no JSON Schema library, so this file carries a small validator for the
keywords the schema uses (draft 2020-12 semantics); a test fails when the schema starts using
a keyword the validator does not know, so the check can never pass by ignoring a rule. Also
checks that every profile's `inference.model` is a GGUF in tools/models.yaml that lists the
profile, so the model download fetches it. Run with:

    uv run pytest packages/sdk/tests/test_profile_schema.py -q
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from polder_sdk.profile import FUSION_KEYS

REPO_ROOT = Path(__file__).resolve().parents[3]
SCHEMA_PATH = REPO_ROOT / "profiles" / "schema.json"
PROFILE_FILES = sorted(
    [
        *(REPO_ROOT / "profiles").glob("*.yaml"),
        *(REPO_ROOT / "profiles" / "community").glob("*.yaml"),
    ]
)
MODELS_FILE = REPO_ROOT / "tools" / "models.yaml"

ANNOTATIONS = {"$schema", "$id", "title", "description", "$defs"}
SUPPORTED = {
    "type",
    "enum",
    "const",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "minItems",
    "uniqueItems",
    "minimum",
    "minLength",
    "pattern",
    "anyOf",
    "$ref",
    "minProperties",
}
TYPES: dict[str, Any] = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, int | float) and not isinstance(v, bool),
}


def _resolve(root: dict[str, Any], ref: str) -> dict[str, Any]:
    assert ref.startswith("#/"), f"only local references are supported: {ref}"
    node: Any = root
    for part in ref[2:].split("/"):
        node = node[part]
    return node


def validate(
    instance: Any, schema: dict[str, Any], root: dict[str, Any], at: str = "$"
) -> list[str]:
    """Errors of ``instance`` against ``schema``, as ``path: problem`` strings."""
    errors: list[str] = []
    if "$ref" in schema:
        errors += validate(instance, _resolve(root, schema["$ref"]), root, at)
    if "type" in schema and not TYPES[schema["type"]](instance):
        return [*errors, f"{at}: expected {schema['type']}, got {type(instance).__name__}"]
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{at}: {instance!r} is not one of {schema['enum']}")
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{at}: must be {schema['const']!r}")
    if "anyOf" in schema and not any(
        not validate(instance, option, root, at) for option in schema["anyOf"]
    ):
        errors.append(f"{at}: matches none of the allowed shapes")
    if isinstance(instance, dict):
        for key in schema.get("required", []):
            if key not in instance:
                errors.append(f"{at}: missing required key {key!r}")
        if len(instance) < schema.get("minProperties", 0):
            errors.append(f"{at}: needs at least {schema['minProperties']} key(s)")
        properties = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for key, value in instance.items():
            if key in properties:
                errors += validate(value, properties[key], root, f"{at}.{key}")
            elif extra is False:
                errors.append(f"{at}: unknown key {key!r}")
            elif isinstance(extra, dict):
                errors += validate(value, extra, root, f"{at}.{key}")
    if isinstance(instance, list):
        if len(instance) < schema.get("minItems", 0):
            errors.append(f"{at}: needs at least {schema['minItems']} item(s)")
        if schema.get("uniqueItems") and len(set(map(json.dumps, instance))) != len(instance):
            errors.append(f"{at}: items must be unique")
        if "items" in schema:
            for index, item in enumerate(instance):
                errors += validate(item, schema["items"], root, f"{at}[{index}]")
    if isinstance(instance, str):
        if len(instance) < schema.get("minLength", 0):
            errors.append(f"{at}: shorter than {schema['minLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            errors.append(f"{at}: does not match {schema['pattern']}")
    if TYPES["number"](instance) and "minimum" in schema and instance < schema["minimum"]:
        errors.append(f"{at}: below the minimum {schema['minimum']}")
    return errors


def _schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _keywords(node: Any, parent: str = "") -> set[str]:
    """Every keyword the schema uses (property names under `properties`/`$defs` excluded)."""
    found: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            if parent not in ("properties", "$defs"):
                found.add(key)
            found |= _keywords(value, key)
    elif isinstance(node, list):
        for item in node:
            found |= _keywords(item, parent)
    return found


def _load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_the_schema_uses_only_keywords_this_validator_checks():
    assert _keywords(_schema()) - ANNOTATIONS - SUPPORTED == set()


def test_profiles_are_committed():
    names = {path.stem for path in PROFILE_FILES}
    assert {"cpu-16gb", "amd-unified-64gb", "apple-silicon-32gb"} <= names


@pytest.mark.parametrize("path", PROFILE_FILES, ids=lambda p: p.stem)
def test_every_profile_validates_against_the_schema(path):
    errors = validate(_load(path), _schema(), _schema())

    assert errors == [], f"{path.relative_to(REPO_ROOT)}:\n" + "\n".join(errors)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda d: d["profile"]["match"].update(gpu="amd"), "unknown key 'gpu'"),
        (lambda d: d["profile"]["match"].update(gpu_vendor="matrox"), "match.gpu_vendor"),
        (lambda d: d["profile"]["match"].update(backends="vulkan"), "expected array"),
        (lambda d: d["profile"]["match"].update(backends=[]), "at least 1 item"),
        (lambda d: d["profile"]["match"].update(memory_gb={}), "at least 1 key"),
        (lambda d: d["profile"]["match"].update(os=["macos", "macos"]), "allowed shapes"),
        (lambda d: d["profile"]["match"].update(unified_memory="yes"), "expected boolean"),
        (lambda d: d["profile"]["inference"].update(ctx_size=0), "below the minimum"),
        (lambda d: d["profile"]["inference"].update(context=8192), "unknown key 'context'"),
        (lambda d: d["profile"].update(fusion={"context_budget_tokens": 0}), "below the minimum"),
        (lambda d: d["profile"].update(fusion={"max_tokens": 0}), "below the minimum"),
        (lambda d: d["profile"].update(fusion={"max_tokens": "1536"}), "expected integer"),
        (lambda d: d["profile"].update(fusion={"max_concurrent_answers": 0}), "below the minimum"),
        (lambda d: d["profile"].update(fusion={"temperature": 0.3}), "unknown key 'temperature'"),
        (lambda d: d["profile"].update(role="desktop"), "is not one of"),
        (lambda d: d["profile"].update(id="Bad_Id"), "does not match"),
        (lambda d: d["profile"]["llama"].update(gpu_layers=-1), "below the minimum"),
        (
            lambda d: d["profile"].setdefault("ollama", {}).update(host="http://192.0.2.10:11434"),
            "match",
        ),
        (lambda d: d.pop("profile"), "missing required key 'profile'"),
    ],
)
def test_the_schema_rejects_what_the_contract_forbids(change, expected):
    document = _load(REPO_ROOT / "profiles" / "amd-unified-64gb.yaml")
    change(document)

    errors = validate(document, _schema(), _schema())

    assert any(expected in error for error in errors), errors


def _models() -> dict[str, dict[str, Any]]:
    raw = yaml.safe_load(MODELS_FILE.read_text(encoding="utf-8"))
    return {entry["name"]: entry for entry in raw["models"]}


def _with_inference_model() -> list[Path]:
    return [
        path
        for path in PROFILE_FILES
        if ((_load(path)["profile"].get("inference") or {}).get("model"))
    ]


@pytest.mark.parametrize("path", _with_inference_model(), ids=lambda p: p.stem)
def test_the_inference_model_is_a_gguf_the_profile_downloads(path):
    header = _load(path)["profile"]
    model = header["inference"]["model"]
    entry = _models().get(model)

    assert entry is not None, f"{header['id']}: {model} is not in tools/models.yaml"
    assert entry["kind"] == "gguf"
    assert header["id"] in (entry.get("profiles") or []), (
        f"tools/models.yaml: add {header['id']} to the profiles of {model}"
    )


def test_every_serving_profile_sets_its_inference_model():
    for path in (REPO_ROOT / "profiles").glob("*.yaml"):
        header = _load(path)["profile"]
        if header["role"] == "serving":
            assert (header.get("inference") or {}).get("model"), header["id"]


def _fusion_example() -> dict[str, Any]:
    raw = yaml.safe_load((REPO_ROOT / "polder.example.yaml").read_text(encoding="utf-8"))
    return raw["fusion"]


def _slot_ctx(header: dict, default_ctx: int) -> int:
    """The context of one inference slot: ctx_size, split over llama.parallel when set (#464).

    llama-server gives each of N slots ctx_size / N tokens, rounded up to 256 (profiles/README.md);
    one slot must hold fusion's whole prompt and answer.
    """
    ctx = int((header.get("inference") or {}).get("ctx_size", default_ctx))
    slots = int((header.get("llama") or {}).get("parallel", 1))
    return -(-(ctx // slots) // 256) * 256


@pytest.mark.parametrize("path", PROFILE_FILES, ids=lambda p: p.stem)
def test_a_larger_context_brings_a_matching_fusion_budget(path):
    """#381: fusion's budget scales with the context of one slot of the inference server.

    The default (polder.example.yaml) fits the default context (tools/models.yaml): it uses
    6000 of the 8192 - 1024 tokens left after the answer. A profile with another ctx_size uses
    the same share of its own room, rounded down to a hundred, and says so in its comment.
    """
    header = _load(path)["profile"]
    default_ctx = yaml.safe_load(MODELS_FILE.read_text(encoding="utf-8"))["memory_fit"][
        "default_ctx_size"
    ]
    ctx = _slot_ctx(header, default_ctx)
    fusion = _fusion_example()
    answer, default_budget = fusion["maxTokens"], fusion["contextBudgetTokens"]
    budget = (header.get("fusion") or {}).get("context_budget_tokens", default_budget)

    expected = (ctx - answer) * default_budget // (default_ctx - answer) // 100 * 100
    if ctx == default_ctx:
        assert budget == default_budget, header["id"]
    else:
        assert budget == expected, f"{header['id']}: fusion.context_budget_tokens {expected}"


@pytest.mark.parametrize("path", PROFILE_FILES, ids=lambda p: p.stem)
def test_a_profile_prompt_budget_and_answer_limit_fit_its_context(path):
    """#447: fusion.context_budget_tokens plus fusion.max_tokens leave an eighth of ctx free.

    The default leaves 1168 of 8192 tokens (14%) after a 6000-token prompt and a 1024-token
    answer. A profile that raises the answer's limit keeps at least an eighth of its context as
    margin for the token estimate, and a profile without the key keeps the default limit.
    """
    header = _load(path)["profile"]
    default_ctx = yaml.safe_load(MODELS_FILE.read_text(encoding="utf-8"))["memory_fit"][
        "default_ctx_size"
    ]
    ctx = _slot_ctx(header, default_ctx)
    fusion = _fusion_example()
    block = header.get("fusion") or {}
    answer = block.get("max_tokens", fusion["maxTokens"])
    budget = block.get("context_budget_tokens", fusion["contextBudgetTokens"])

    assert budget + answer <= ctx - ctx // 8, f"{header['id']}: {budget} + {answer} in {ctx}"
    if ctx == default_ctx:
        assert "max_tokens" not in block, header["id"]


@pytest.mark.parametrize("path", PROFILE_FILES, ids=lambda p: p.stem)
def test_concurrent_answers_stay_within_the_slots(path):
    """#529: more answers than llama.parallel would only wait in the inference server."""
    header = _load(path)["profile"]
    answers = (header.get("fusion") or {}).get("max_concurrent_answers", 1)

    assert answers <= (header.get("llama") or {}).get("parallel", 1), header["id"]


def test_the_schema_knows_every_fusion_key_of_a_profile():
    assert set(_schema()["$defs"]["fusion"]["properties"]) == set(FUSION_KEYS)


def test_models_name_only_existing_profiles():
    known = {path.stem for path in PROFILE_FILES}
    for name, entry in _models().items():
        unknown = set(entry.get("profiles") or []) - known
        assert not unknown, f"tools/models.yaml: {name} names unknown profiles {unknown}"
