"""Every code the setup jobs send for a text has that text in the wizard's catalogs (#261, #391).

run-all and polder_sdk word their errors and warnings in English and send a code with them, so
the web app can say them in the page language (apps/web/src/app/pages/setup/setup-texts.ts). A
code added on the server without a text in ``public/i18n/{en,nl}`` would show in English; a code
the page lists but the server never sends is dead text. This test reads the codes from the
Python sources, the lists from setup-texts.ts, and the catalogs, and fails until they agree.
The sources are tools/setup_jobs.py, the tools it runs (download-models.py, model-pack.py,
setup_bench.py), the launcher's Start menu shortcut, and polder_sdk. Offline; reads only
repository files.

    uv run pytest tools/tests/test_setup_text_codes.py -q
"""

from __future__ import annotations

import ast
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

import setup_jobs
from polder_sdk import libreoffice
from polder_sdk.profile import SELECTION_NOTICE_CODES, SELECTION_WARNING_CODES

TOOLS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = TOOLS_DIR.parent
CATALOGS = REPO_ROOT / "apps" / "web" / "public" / "i18n"
TEXTS_TS = REPO_ROOT / "apps" / "web" / "src" / "app" / "pages" / "setup" / "setup-texts.ts"
SDK = REPO_ROOT / "packages" / "sdk" / "src" / "polder_sdk"
SHORTCUT = REPO_ROOT / "packages" / "launcher" / "src" / "polder_launcher" / "shortcut.py"
LANGS = ("en", "nl")


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else ""


def _codes_of(node: ast.expr, where: str) -> set[str]:
    """A literal code, a choice between literals, ``a or "code"``, or an f-string
    ``<prefix>_leads_to_{code}`` / ``path_{code}`` over LOCATION_CODES."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.IfExp):
        return _codes_of(node.body, where) | _codes_of(node.orelse, where)
    if isinstance(node, ast.BoolOp):
        # `exc.code or "pack_damaged"`: the literal is the code the tool itself gives.
        return {
            value.value
            for value in node.values
            if isinstance(value, ast.Constant) and isinstance(value.value, str)
        }
    if isinstance(node, ast.JoinedStr):
        prefix = "".join(
            part.value
            for part in node.values
            if isinstance(part, ast.Constant) and isinstance(part.value, str)
        )
        assert prefix.endswith(("_leads_to_", "path_")), f"{where}: a code must be a literal"
        return {prefix + kind for kind in setup_jobs.LOCATION_CODES}
    raise AssertionError(f"{where}: line {node.lineno}: a code must be a literal")


#: The fields of Step and JobPlan that hold the code of an error the runner sets.
CODE_FIELDS = ("timeout_code", "restart_failed_code")


def _is_code_field_default(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id in CODE_FIELDS
        and node.value is not None
    )


def _job_error_codes() -> set[str]:
    """The error codes tools/setup_jobs.py and polder_sdk.libreoffice send for a job's error."""
    codes: set[str] = set()
    for node in ast.walk(_tree(TOOLS_DIR / "setup_jobs.py")):
        if (
            isinstance(node, ast.Call)
            and _name(node) in ("JobError", "_emit_error")
            and len(node.args) > 1
            # Not `_emit_error(str(exc), exc.code, ...)`, which passes a raised code on.
            and not isinstance(node.args[1], ast.Attribute)
        ):
            codes |= _codes_of(node.args[1], "setup_jobs.py")
        elif isinstance(node, ast.Call) and _name(node) == "coded":
            if isinstance(node.args[0], ast.Constant):
                codes |= _codes_of(node.args[0], "setup_jobs.py")
        elif isinstance(node, ast.keyword) and node.arg in CODE_FIELDS:
            codes |= _codes_of(node.value, "setup_jobs.py")
        elif _is_code_field_default(node):
            assert isinstance(node, ast.AnnAssign)
            assert node.value is not None
            codes |= _codes_of(node.value, "setup_jobs.py")
    codes |= _libreoffice_codes()[0]
    codes |= _tool_codes()
    return codes


#: The calls of the tools that carry a code, and where it stands among their arguments: the
#: second one for an error class (``Error(message, "code", **values)``) and ``progress.error``;
#: the fifth for ``_fail`` of download-models.py. The download errors give theirs as the keyword
#: ``code="..."``, which every call is scanned for.
TOOL_CALLS = {
    "BenchStepError": 1,
    "ServerExitedError": 1,
    "LauncherError": 1,
    "PackError": 1,
    "error": 1,
    "_fail": 4,
}


def _tool_codes() -> set[str]:
    """The codes download-models.py, model-pack.py, setup_bench.py and the launcher's Start menu
    shortcut give their errors, which run-all passes on as a job's error."""
    codes: set[str] = set()
    for path in (
        TOOLS_DIR / "download-models.py",
        TOOLS_DIR / "model-pack.py",
        TOOLS_DIR / "setup_bench.py",
        SHORTCUT,
    ):
        for node in ast.walk(_tree(path)):
            if isinstance(node, ast.Call):
                index = TOOL_CALLS.get(_name(node))
                if index is not None and len(node.args) > index:
                    argument = node.args[index]
                    # `exc.code` passes a code on; a tuple of the tool's own is read below.
                    if not isinstance(argument, ast.Attribute):
                        codes |= _codes_of(argument, path.name)
                for keyword in node.keywords:
                    # A name or attribute passes on a code given elsewhere in the tool.
                    if keyword.arg == "code" and not isinstance(
                        keyword.value, ast.Attribute | ast.Name
                    ):
                        codes |= _codes_of(keyword.value, path.name)
            elif isinstance(node, ast.FunctionDef) and node.name == "_extract_one":
                # `return (message, "code", {...})`
                for item in ast.walk(node):
                    if (
                        isinstance(item, ast.Return)
                        and isinstance(item.value, ast.Tuple)
                        and len(item.value.elts) == 3
                    ):
                        codes |= _codes_of(item.value.elts[1], path.name)
    return codes


def _libreoffice_codes() -> tuple[set[str], set[str]]:
    """``(error codes, network block problem codes)`` of polder_sdk/libreoffice.py.

    The errors that :func:`polder_sdk.libreoffice.wrapper` raises are the block's problems
    (``Confinement.problem_code``), never a job's error.
    """
    errors: set[str] = set()
    problems: set[str] = set()
    tree = _tree(SDK / "libreoffice.py")
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef):
            continue
        for node in ast.walk(function):
            if isinstance(node, ast.Call) and _name(node) == "LibreOfficeError":
                if len(node.args) > 1:
                    target = problems if function.name == "wrapper" else errors
                    target |= _codes_of(node.args[1], "libreoffice.py")
            elif (
                isinstance(node, ast.keyword)
                and node.arg == "problem_code"
                and isinstance(node.value, ast.Constant)
            ):
                problems |= _codes_of(node.value, "libreoffice.py")
    return errors, problems


def _folder_warning_codes() -> set[str]:
    codes: set[str] = set()
    for node in ast.walk(_tree(TOOLS_DIR / "setup_jobs.py")):
        if isinstance(node, ast.Call) and _name(node) == "JobWarning":
            codes |= _codes_of(node.args[0], "setup_jobs.py")
    return codes


def _selection_notice_codes() -> set[str]:
    """The codes of the ``notify("code", ...)`` calls of polder_sdk/profile.py."""
    codes: set[str] = set()
    for node in ast.walk(_tree(SDK / "profile.py")):
        if isinstance(node, ast.Call) and _name(node) == "notify" and node.args:
            codes |= _codes_of(node.args[0], "profile.py")
    return codes


def _selection_warning_codes() -> set[str]:
    """The codes polder_sdk/profile.py gives its warnings: ``warn("code", ...)`` and the
    ``("code", text, values)`` entries of select_profile."""
    codes: set[str] = set()
    for node in ast.walk(_tree(SDK / "profile.py")):
        if (
            isinstance(node, ast.Call)
            and _name(node) == "warn"
            and node.args
            # Not `warn(code, ...)`, which passes the entries below on.
            and not isinstance(node.args[0], ast.Name)
        ):
            codes |= _codes_of(node.args[0], "profile.py")
        elif (
            isinstance(node, ast.Call)
            and _name(node) == "append"
            and node.args
            and isinstance(node.args[0], ast.Tuple)
            and len(node.args[0].elts) == 3
        ):
            codes |= _codes_of(node.args[0].elts[0], "profile.py")
    return codes


def _ts_list(name: str) -> set[str]:
    source = TEXTS_TS.read_text(encoding="utf-8")
    block = source.split(f"export const {name}", 1)[1].split("];", 1)[0]
    block = block.split("= [", 1)[1]
    return {part.strip().strip(",").strip("'") for part in block.split(",") if part.strip()}


def _catalog(lang: str, area: str, *path: str) -> dict[str, Any]:
    node: Any = json.loads((CATALOGS / lang / f"{area}.json").read_text(encoding="utf-8"))
    for part in path:
        node = node[part]
    assert isinstance(node, dict)
    for key, text in node.items():
        assert isinstance(text, str), f"{lang}/{area}.json {'.'.join(path)}.{key} is not a text"
        assert text.strip(), f"{lang}/{area}.json {'.'.join(path)}.{key} is empty"
    return node


def test_the_sources_have_the_known_codes() -> None:
    """A guard for the reader: the scans find codes, so the tests below mean something."""
    assert {"folder_missing", "folder_inside_protected", "timed_out", "restart_failed"} <= (
        _job_error_codes()
    )
    assert {"libreoffice_not_found", "libreoffice_unconfined"} <= _libreoffice_codes()[0]
    assert {"folder_on_share", "folder_leads_to_share"} == _folder_warning_codes()
    assert {"backends_inferred", "llama_lists_no_gpu"} <= _selection_warning_codes()
    assert {"hardware_changed_kept", "hardware_changed_fallback_kept"} == _selection_notice_codes()
    assert {
        "download_sha_mismatch",
        "download_http_error",
        "download_gated",
        "pack_damaged",
        "pack_checksum_mismatch",
        "benchmark_port_taken",
        "shortcut_write_failed",
        "path_device",
        "path_share",
        "libreoffice_choice_damaged",
    } <= _job_error_codes()


@pytest.mark.parametrize(
    ("server", "ts_name", "area", "path"),
    [
        (_job_error_codes, "SETUP_JOB_ERROR_CODES", "setup", ("job", "errors")),
        (_folder_warning_codes, "FOLDER_WARNING_CODES", "setup", ("steps", "folder", "warnings")),
        (
            _selection_warning_codes,
            "SELECTION_WARNING_CODES",
            "setup",
            ("steps", "hardware", "warnings"),
        ),
        (
            _selection_notice_codes,
            "SELECTION_NOTICE_CODES",
            "setup",
            ("steps", "hardware", "notices"),
        ),
        (
            lambda: _libreoffice_codes()[1],
            "CONFINEMENT_PROBLEM_CODES",
            "admin",
            ("libreoffice", "blockProblems"),
        ),
    ],
    ids=[
        "job-errors",
        "folder-warnings",
        "selection-warnings",
        "selection-notices",
        "block-problems",
    ],
)
def test_every_code_has_a_text_and_the_page_lists_it(
    server: Callable[[], set[str]], ts_name: str, area: str, path: tuple[str, ...]
) -> None:
    codes = server()
    assert _ts_list(ts_name) == codes, f"{ts_name} in setup-texts.ts"
    for lang in LANGS:
        assert set(_catalog(lang, area, *path)) == codes, f"{lang}/{area}.json {'.'.join(path)}"


def test_the_python_lists_name_the_codes_the_sources_use() -> None:
    assert set(SELECTION_WARNING_CODES) == _selection_warning_codes()
    assert set(SELECTION_NOTICE_CODES) == _selection_notice_codes()
    assert set(libreoffice.CONFINEMENT_PROBLEM_CODES) == _libreoffice_codes()[1]


def _serving_profiles() -> dict[str, str]:
    """``{id: reason}`` of the serving profiles shipped in profiles/ (the wizard offers these)."""
    found: dict[str, str] = {}
    for path in sorted((REPO_ROOT / "profiles").glob("*.yaml")):
        block = yaml.safe_load(path.read_text(encoding="utf-8"))["profile"]
        if block.get("role") == "serving":
            found[block["id"]] = block.get("reason", "")
    return found


def test_every_shipped_serving_profile_ends_the_sentence_in_both_languages() -> None:
    profiles = _serving_profiles()
    assert profiles, "no serving profile found"
    assert _ts_list("PROFILE_REASON_IDS") == set(profiles)
    english = _catalog("en", "setup", "steps", "hardware", "profiles")
    # The English text is the profile's own reason, so both say the same.
    assert english == profiles
    assert set(_catalog("nl", "setup", "steps", "hardware", "profiles")) == set(profiles)
