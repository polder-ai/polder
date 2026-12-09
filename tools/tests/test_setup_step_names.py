"""Every step id the setup jobs report has a name in the wizard's catalogs (#261).

The wizard (apps/web/src/app/pages/setup) shows ``progress.step`` through
``setup.job.steps.<id>`` in ``public/i18n/{en,nl}/setup.json``. A step added to
``tools/setup_jobs.py`` without a text there would show as its raw id, so this test reads the ids
from the source and fails until both catalogs name it. Offline; reads only repository files.

    uv run pytest tools/tests/test_setup_step_names.py -q
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

import setup_jobs

TOOLS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = TOOLS_DIR.parent
CATALOGS = REPO_ROOT / "apps" / "web" / "public" / "i18n"
STATE_TS = REPO_ROOT / "apps" / "web" / "src" / "app" / "pages" / "setup" / "setup.state.ts"


def _server_step_ids() -> set[str]:
    """Names of every ``Step(...)`` in tools/setup_jobs.py, plus its restart step."""
    tree = ast.parse((TOOLS_DIR / "setup_jobs.py").read_text(encoding="utf-8"))
    ids = {setup_jobs.RESTART_STEP}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "Step"
        ):
            keyword = next((k.value for k in node.keywords if k.arg == "name"), None)
            first = node.args[0] if node.args else keyword
            name = first.value if isinstance(first, ast.Constant) else None
            assert isinstance(name, str), (
                f"line {node.lineno}: a Step needs a literal name, so the wizard can translate it"
            )
            ids.add(name)
    return ids


def _catalog_step_ids(lang: str) -> set[str]:
    path = CATALOGS / lang / "setup.json"
    steps = json.loads(path.read_text(encoding="utf-8"))["job"]["steps"]
    for step_id, text in steps.items():
        assert isinstance(text, str), f"{lang}: {step_id} is not a text"
        assert text.strip(), f"{lang}: {step_id} has no text"
    return set(steps)


def test_the_source_has_the_known_steps() -> None:
    """A guard for the reader: the scan finds the steps, so the tests below mean something."""
    assert {"hardware", "configs", "verify", "filesystem-root", "restart"} <= _server_step_ids()


@pytest.mark.parametrize("lang", ["en", "nl"])
def test_every_step_id_has_a_name(lang: str) -> None:
    missing = _server_step_ids() - _catalog_step_ids(lang)
    assert not missing, f"{lang}/setup.json job.steps lacks {sorted(missing)}"


@pytest.mark.parametrize("lang", ["en", "nl"])
def test_no_name_for_a_step_the_server_never_sends(lang: str) -> None:
    extra = _catalog_step_ids(lang) - _server_step_ids()
    assert not extra, f"{lang}/setup.json job.steps names steps that do not exist: {sorted(extra)}"


def test_the_page_lists_the_same_ids() -> None:
    """``SETUP_STEP_IDS`` in setup.state.ts decides which ids the page translates."""
    source = STATE_TS.read_text(encoding="utf-8")
    block = source.split("export const SETUP_STEP_IDS", 1)[1].split("];", 1)[0]
    listed = {part.split("'")[1] for part in block.splitlines() if part.strip().startswith("'")}
    assert listed == _server_step_ids()
