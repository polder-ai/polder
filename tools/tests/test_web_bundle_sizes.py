"""Tests for tools/web-bundle-sizes.mjs: the size table of the web bundle (#190).

Offline: each test writes a synthetic ``dist/web`` (a stats file plus a few scripts) into a
temporary directory and runs the Node script on it. Skipped when ``node`` is not on PATH.

    uv run pytest tools/tests/test_web_bundle_sizes.py -q
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = REPO_ROOT / "tools" / "web-bundle-sizes.mjs"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not on PATH")

#: Compresses far below its size, and is above the 1024 bytes that brotli is skipped for.
COMPRESSIBLE = "const value = 'polder';\n" * 400
#: Just under the limit, and so compressible that brotli would shrink it to a few bytes.
SMALL = "a" * 1000


def _output(entry: str | None, imports: list[tuple[str, str]]) -> dict[str, Any]:
    output: dict[str, Any] = {
        "imports": [{"path": path, "kind": kind} for path, kind in imports],
        "inputs": {},
        "bytes": 0,
    }
    if entry is not None:
        output["entryPoint"] = entry
    return output


def _dist(
    tmp_path: Path,
    files: dict[str, str],
    outputs: dict[str, dict[str, Any]],
) -> Path:
    dist = tmp_path / "dist" / "web"
    browser = dist / "browser"
    browser.mkdir(parents=True)
    for name, content in files.items():
        (browser / name).write_text(content, encoding="utf-8")
    (dist / "browser-stats.json").write_text(json.dumps({"inputs": {}, "outputs": outputs}))
    return dist


def _standard_dist(tmp_path: Path) -> Path:
    """main imports `shared` statically and `chat` dynamically; chat imports main back."""
    return _dist(
        tmp_path,
        {
            "main-AAAA.js": COMPRESSIBLE,
            "chunk-SHARED.js": COMPRESSIBLE + "// shared\n",
            "chunk-CHAT.js": COMPRESSIBLE + "// chat\n" * 2,
            "chunk-ORPHAN.js": COMPRESSIBLE + "// orphan\n" * 3,
            "styles-BBBB.css": "body { margin: 0; }\n" * 100,
        },
        {
            "main-AAAA.js": _output(
                "src/main.ts",
                [
                    ("chunk-SHARED.js", "import-statement"),
                    ("chunk-CHAT.js", "dynamic-import"),
                    ("marked-katex-extension", "dynamic-import"),
                ],
            ),
            "chunk-SHARED.js": _output(None, [("main-AAAA.js", "import-statement")]),
            "chunk-CHAT.js": _output(
                "src/app/pages/chat/chat.routes.ts",
                [("main-AAAA.js", "import-statement"), ("chunk-SHARED.js", "import-statement")],
            ),
            "chunk-ORPHAN.js": _output(None, [("main-AAAA.js", "import-statement")]),
            "styles-BBBB.css": _output("angular:styles/global:styles", []),
            # Inlined into a component, so there is no file for it.
            "thing.component-CCCC.css": _output(None, []),
        },
    )


def _angular_json(tmp_path: Path, budgets: list[dict[str, str]]) -> Path:
    path = tmp_path / "angular.json"
    configuration = {"production": {"budgets": budgets}}
    path.write_text(
        json.dumps(
            {"projects": {"web": {"architect": {"build": {"configurations": configuration}}}}}
        )
    )
    return path


def _run(
    dist: Path,
    angular_json: Path,
    summary: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    assert NODE is not None
    env = {k: v for k, v in os.environ.items() if k != "GITHUB_STEP_SUMMARY"}
    if summary is not None:
        env["GITHUB_STEP_SUMMARY"] = str(summary)
    return subprocess.run(
        [NODE, str(SCRIPT), str(dist), "--angular-json", str(angular_json)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=60,
    )


def _rows(stdout: str) -> dict[str, list[str]]:
    rows: dict[str, list[str]] = {}
    for line in stdout.splitlines():
        if line.startswith("| ") and not line.startswith(("| File", "| ---")):
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            rows[cells[0]] = cells[1:]
    return rows


def test_initial_closure_follows_static_imports_only(tmp_path: Path) -> None:
    dist = _standard_dist(tmp_path)
    result = _run(dist, _angular_json(tmp_path, []))
    assert result.returncode == 0, result.stderr
    rows = _rows(result.stdout)
    assert rows["main-AAAA.js"][:2] == ["initial", "main"]
    assert rows["chunk-SHARED.js"][:2] == ["initial", "-"]
    assert rows["styles-BBBB.css"][:2] == ["initial", "styles"]
    # A dynamic import starts a lazy chunk, named after its entry file.
    assert rows["chunk-CHAT.js"][:2] == ["lazy", "chat-routes"]
    # It imports main, but main does not import it.
    assert rows["chunk-ORPHAN.js"][:2] == ["lazy", "-"]
    # The CSS that has no file in browser/ is not listed.
    assert "thing.component-CCCC.css" not in rows
    assert "**Initial total**" in rows


def test_initial_files_come_first_then_by_size(tmp_path: Path) -> None:
    dist = _standard_dist(tmp_path)
    names = list(_rows(_run(dist, _angular_json(tmp_path, [])).stdout))
    assert names[:-1] == [
        "chunk-SHARED.js",
        "main-AAAA.js",
        "styles-BBBB.css",
        "chunk-ORPHAN.js",
        "chunk-CHAT.js",
    ]
    assert names[-1] == "**Initial total**"


def test_compressible_content_has_a_smaller_brotli_size(tmp_path: Path) -> None:
    dist = _standard_dist(tmp_path)
    rows = _rows(_run(dist, _angular_json(tmp_path, [])).stdout)
    raw, brotli = (float(cell) for cell in rows["main-AAAA.js"][2:])
    assert raw > 9
    assert brotli < raw / 10


def test_file_below_1024_bytes_reports_raw_size(tmp_path: Path) -> None:
    dist = _dist(
        tmp_path,
        {"main-AAAA.js": SMALL},
        {"main-AAAA.js": _output("src/main.ts", [])},
    )
    result = _run(dist, _angular_json(tmp_path, []))
    assert result.returncode == 0, result.stderr
    raw, brotli = _rows(result.stdout)["main-AAAA.js"][2:]
    assert raw == brotli == "1.0"


def test_windows_separators_in_stats_keys_match_files(tmp_path: Path) -> None:
    dist = _dist(
        tmp_path,
        {"main-AAAA.js": COMPRESSIBLE},
        {"sub\\main-AAAA.js": _output("src\\main.ts", [])},
    )
    result = _run(dist, _angular_json(tmp_path, []))
    assert result.returncode == 0, result.stderr
    assert _rows(result.stdout)["main-AAAA.js"][:2] == ["initial", "main"]


def test_budgets_are_listed_and_a_missing_name_warns(tmp_path: Path) -> None:
    dist = _standard_dist(tmp_path)
    budgets = [
        {"type": "initial", "maximumWarning": "420kb", "maximumError": "500kb"},
        {"type": "bundle", "name": "chat-routes", "maximumWarning": "1kb", "maximumError": "2kb"},
        {"type": "bundle", "name": "gone-routes", "maximumWarning": "1kb", "maximumError": "2kb"},
    ]
    result = _run(dist, _angular_json(tmp_path, budgets))
    assert result.returncode == 0, result.stderr
    assert "initial (warning 420kb, error 500kb)" in result.stdout
    warnings = [line for line in result.stdout.splitlines() if line.startswith("::warning::")]
    assert len(warnings) == 1
    assert '"gone-routes"' in warnings[0]


def test_summary_is_appended_when_the_env_var_is_set(tmp_path: Path) -> None:
    dist = _standard_dist(tmp_path)
    summary = tmp_path / "summary.md"
    summary.write_text("earlier step\n", encoding="utf-8")
    result = _run(dist, _angular_json(tmp_path, []), summary)
    assert result.returncode == 0, result.stderr
    text = summary.read_text(encoding="utf-8")
    assert text.startswith("earlier step\n")
    assert "## Web bundle sizes" in text
    assert "main-AAAA.js" in text


def test_no_summary_file_without_the_env_var(tmp_path: Path) -> None:
    dist = _standard_dist(tmp_path)
    result = _run(dist, _angular_json(tmp_path, []))
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "summary.md").exists()


def test_missing_stats_file_exits_with_1(tmp_path: Path) -> None:
    dist = tmp_path / "dist" / "web"
    (dist / "browser").mkdir(parents=True)
    summary = tmp_path / "summary.md"
    result = _run(dist, _angular_json(tmp_path, []), summary)
    assert result.returncode == 1
    assert "browser-stats.json" in result.stderr
    assert not summary.exists()


def test_stats_without_main_entry_exits_with_1(tmp_path: Path) -> None:
    dist = _dist(
        tmp_path,
        {"chunk-X.js": COMPRESSIBLE},
        {"chunk-X.js": _output("src/other.ts", [])},
    )
    result = _run(dist, _angular_json(tmp_path, []))
    assert result.returncode == 1
    assert "src/main.ts" in result.stderr
