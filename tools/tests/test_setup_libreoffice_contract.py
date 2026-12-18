"""The gateway's LibreOffice contract (packages/shared-types) matches the setup jobs (#239).

The gateway validates the request and the web page lists the job kinds from
``packages/shared-types/src/index.ts``; ``tools/setup_jobs.py`` and ``polder_sdk.libreoffice``
decide what is accepted. A name or kind added on one side only would be refused by the other, so
this test reads the TypeScript source and compares. Offline; reads repository files only.

    uv run pytest tools/tests/test_setup_libreoffice_contract.py -q
"""

from __future__ import annotations

import re
from pathlib import Path

import setup_jobs
from polder_sdk import libreoffice

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SHARED_TYPES = REPO_ROOT / "packages" / "shared-types" / "src"


def _ts_list(name: str) -> list[str]:
    """The string literals of ``export const NAME ... = [ ... ];`` in index.ts."""
    source = (SHARED_TYPES / "index.ts").read_text(encoding="utf-8")
    match = re.search(rf"export const {name}\b[^=]*=\s*\[(.*?)\];", source, re.DOTALL)
    assert match, f"{name} not found in packages/shared-types/src/index.ts"
    return re.findall(r"'([^']+)'", match.group(1))


def test_the_job_kinds_are_the_same_on_both_sides() -> None:
    assert _ts_list("SETUP_JOB_KINDS") == list(setup_jobs.KINDS)


def test_the_type_union_names_the_two_kinds() -> None:
    source = (SHARED_TYPES / "setup.ts").read_text(encoding="utf-8")
    union = source.split("export type SetupJobKind", 1)[1].split(";", 1)[0]
    assert re.findall(r"'([^']+)'", union) == list(setup_jobs.KINDS)


def test_the_program_names_are_the_same_on_both_sides() -> None:
    assert _ts_list("SETUP_LIBREOFFICE_BINARY_NAMES") == list(libreoffice.BINARY_NAMES)


def test_the_gateway_lists_no_more_installations_than_the_job_reports() -> None:
    source = (SHARED_TYPES / "index.ts").read_text(encoding="utf-8")
    match = re.search(r"export const SETUP_MAX_FOUND_LIBREOFFICE\s*=\s*(\d+);", source)
    assert match
    assert int(match.group(1)) >= setup_jobs.FIND_LIBREOFFICE_MAX


def test_the_result_types_name_the_fields_the_steps_emit() -> None:
    source = (SHARED_TYPES / "setup.ts").read_text(encoding="utf-8")
    for field in ("installations", "current", "problem", "enabled", "path", "version", "restarted"):
        assert re.search(rf"\b{field}\??:", source), field


def test_the_confinement_type_names_the_fields_the_step_emits() -> None:
    source = (SHARED_TYPES / "setup.ts").read_text(encoding="utf-8")
    body = source.split("export interface LibreOfficeConfinement", 1)[1].split("}", 1)[0]
    code = sorted(libreoffice.CONFINEMENT_PROBLEM_CODES)[0]
    emitted = libreoffice.Confinement(False, "none", "why", problem_code=code).to_dict()
    assert sorted(re.findall(r"^\s*(\w+)\??:", body, re.MULTILINE)) == sorted(emitted)
    assert re.search(r"\bconfinement\?: LibreOfficeConfinement;", source)
