"""Tests for bundle mode: reading bundle.json, and the entry-point runner.

uv run pytest packages/sdk/tests/test_bundle.py -q
"""

from __future__ import annotations

import json
import subprocess
import sys
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any

import pytest

from polder_sdk import bundle
from polder_sdk.bundle import Detection, detect_bundle, find_bundle


def _marker(root: Path, **overrides: Any) -> Path:
    data: dict[str, Any] = {
        "version": 1,
        "release": "0.1.0b1",
        "os": sys.platform,
        "arch": "x86_64",
        "runtime": {
            "python": "runtime/python",
            "node": "runtime/node",
            "llama_cpp": "runtime/llama.cpp",
        },
    }
    data.update(overrides)
    root.mkdir(parents=True, exist_ok=True)
    path = root / "bundle.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _with_tesseract(root: Path, **overrides: Any) -> Path:
    runtime = {"python": "runtime/python", "tesseract": "runtime/tesseract"}
    return _marker(root, **{"runtime": runtime, **overrides})


@pytest.mark.parametrize(
    ("platform", "program"), [("win32", "tesseract.exe"), ("darwin", "tesseract")]
)
def test_the_marker_names_the_bundled_tesseract(tmp_path, platform, program):
    _with_tesseract(tmp_path, os=platform)

    found = detect_bundle(tmp_path, platform=platform).bundle

    assert found is not None
    assert found.tesseract_dir == tmp_path / "runtime" / "tesseract"
    assert found.tesseract == tmp_path / "runtime" / "tesseract" / program
    assert found.tessdata_dir == tmp_path / "runtime" / "tesseract" / "tessdata"


def test_a_bundle_without_tesseract_has_none(tmp_path):
    _marker(tmp_path)

    found = find_bundle(tmp_path)

    assert found is not None
    assert (found.tesseract_dir, found.tesseract, found.tessdata_dir) == (None, None, None)


def test_a_tesseract_outside_the_bundle_is_refused(tmp_path):
    _with_tesseract(tmp_path, runtime={"python": "runtime/python", "tesseract": "../tesseract"})

    assert "runtime.tesseract" in detect_bundle(tmp_path).problem


def test_the_current_bundle_is_the_one_whose_python_runs(tmp_path):
    _with_tesseract(tmp_path / "bundle")
    python = tmp_path / "bundle" / "runtime" / "python"
    python.mkdir(parents=True)

    found = bundle.current_bundle(python)

    assert found is not None
    assert found.root == (tmp_path / "bundle").resolve()


def test_another_python_inside_a_bundle_folder_is_not_in_the_bundle(tmp_path, monkeypatch):
    """Neither a venv below the bundle nor POLDER_ROOT makes this process a bundle's."""
    _with_tesseract(tmp_path)
    venv = tmp_path / "checkout" / ".venv"
    venv.mkdir(parents=True)
    monkeypatch.setenv("POLDER_ROOT", str(tmp_path))

    assert bundle.current_bundle(venv) is None
    assert bundle.current_bundle() is None


def test_a_checkout_without_a_marker_is_no_bundle_and_no_problem(tmp_path):
    assert detect_bundle(tmp_path) == Detection(None, "")
    assert find_bundle(tmp_path) is None


def test_a_valid_marker_names_the_runtimes_under_the_root(tmp_path):
    root = tmp_path / "Pölder bundle"
    _marker(root)

    found = find_bundle(root)

    assert found is not None
    assert found.root == root
    assert (found.version, found.release, found.os, found.arch) == (
        1,
        "0.1.0b1",
        sys.platform,
        "x86_64",
    )
    assert found.python_dir == root / "runtime" / "python"
    assert found.node_dir == root / "runtime" / "node"
    assert found.llama_cpp_dir == root / "runtime" / "llama.cpp"
    assert found.marker == root / "bundle.json"


@pytest.mark.parametrize(
    ("platform", "python", "node"),
    [
        ("win32", ("python.exe",), ("node.exe",)),
        ("darwin", ("bin", "python3"), ("bin", "node")),
        ("linux", ("bin", "python3"), ("bin", "node")),
    ],
)
def test_the_executables_follow_the_upstream_archive_layout(tmp_path, platform, python, node):
    _marker(tmp_path, os=platform)

    found = detect_bundle(tmp_path, platform=platform).bundle

    assert found is not None
    assert found.python == tmp_path.joinpath("runtime", "python", *python)
    assert found.node == tmp_path.joinpath("runtime", "node", *node)


def test_the_gateway_is_the_default_node_app(tmp_path):
    _marker(tmp_path)

    found = find_bundle(tmp_path)

    assert found is not None
    app = found.node_app("@polder-ai/api")
    assert app is not None
    assert app.dir == tmp_path / "apps" / "api"
    assert app.main == tmp_path / "apps" / "api" / "dist" / "main.js"
    assert found.node_app("@polder-ai/web") is None


def test_the_marker_can_name_its_own_node_apps(tmp_path):
    _marker(tmp_path, node_apps={"@x/app": {"dir": "srv/app", "main": "out/index.js"}})

    found = find_bundle(tmp_path)

    assert found is not None
    assert found.node_app("@polder-ai/api") is None
    app = found.node_app("@x/app")
    assert app is not None
    assert app.main == tmp_path / "srv" / "app" / "out" / "index.js"


def test_node_and_llama_cpp_are_optional(tmp_path):
    _marker(tmp_path, runtime={"python": "py"}, release=None)

    found = find_bundle(tmp_path)

    assert found is not None
    assert found.node_dir is None
    assert found.node is None
    assert found.llama_cpp_dir is None
    assert found.release == ""


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"version": 2}, "schema version 2"),
        ({"version": True}, "`version` must be an integer"),
        ({"version": "1"}, "`version` must be an integer"),
        ({"os": "plan9"}, "built for plan9"),
        ({"os": ""}, "`os`"),
        ({"arch": 64}, "`arch`"),
        ({"runtime": "runtime/python"}, "`runtime` must be an object"),
        ({"runtime": {"node": "runtime/node"}}, "runtime.python"),
        ({"runtime": {"python": "/opt/python"}}, "inside the bundle"),
        ({"runtime": {"python": "C:/Python"}}, "inside the bundle"),
        ({"runtime": {"python": "runtime\\python"}}, "written with /"),
        ({"runtime": {"python": "../python"}}, "stay inside the bundle"),
        ({"runtime": {"python": "runtime/../../python"}}, "stay inside the bundle"),
        ({"runtime": {"python": "runtime/python", "node": ""}}, "runtime.node"),
        ({"node_apps": ["apps/api"]}, "`node_apps` must be an object"),
        ({"node_apps": {"@polder-ai/api": "apps/api"}}, "with `dir` and `main`"),
        ({"node_apps": {"@polder-ai/api": {"dir": "apps/api"}}}, "main"),
    ],
)
def test_an_unusable_marker_is_no_bundle_and_says_why(tmp_path, overrides, reason):
    _marker(tmp_path, **overrides)

    detection = detect_bundle(tmp_path)

    assert detection.bundle is None
    assert not detection.is_bundle
    assert reason in detection.problem
    assert "bundle.json" in detection.problem


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"{not json", "not valid UTF-8 JSON"),
        (b"\xff\xfe{}", "not valid UTF-8 JSON"),
        (b"[1, 2]", "not a JSON object"),
        (b"null", "not a JSON object"),
        (b" " * (bundle.MARKER_MAX_BYTES + 1), "larger than"),
    ],
)
def test_a_broken_marker_never_raises(tmp_path, content, reason):
    (tmp_path / "bundle.json").write_bytes(content)

    detection = detect_bundle(tmp_path)

    assert detection.bundle is None
    assert reason in detection.problem


def test_a_folder_called_bundle_json_is_a_problem_not_a_crash(tmp_path):
    (tmp_path / "bundle.json").mkdir()

    detection = detect_bundle(tmp_path)

    assert detection.bundle is None
    assert "not a regular file" in detection.problem


# ---------------------------------------------------------------------------
# The entry-point runner
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_script(tmp_path, monkeypatch):
    """A console script `polder-fake` provided by a module the test writes."""
    module = tmp_path / "fake_console_target.py"
    module.write_text(
        "import sys\nseen = []\ndef main():\n    seen.append(list(sys.argv))\n    return 7\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(sys, "argv", list(sys.argv))
    entry = EntryPoint(
        name="polder-fake", value="fake_console_target:main", group="console_scripts"
    )

    def entry_points(*, group: str, name: str) -> list[EntryPoint]:
        return [entry] if (group, name) == ("console_scripts", "polder-fake") else []

    monkeypatch.setattr(bundle, "entry_points", entry_points)
    yield
    sys.modules.pop("fake_console_target", None)


def test_the_runner_calls_the_console_script_with_its_own_command_line(fake_script):
    assert bundle.main(["run", "polder-fake", "--port", "7778"]) == 7

    import fake_console_target  # the module the fixture wrote

    assert fake_console_target.seen == [["polder-fake", "--port", "7778"]]


def test_an_unknown_command_is_a_clear_error(fake_script, capsys):
    assert bundle.console_script("polder-missing") is None
    assert bundle.main(["run", "polder-missing"]) == 2
    assert "polder-missing" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [[], ["run"], ["start", "polder-fake"]])
def test_the_runner_needs_run_and_a_name(argv, capsys):
    assert bundle.main(argv) == 2
    assert "usage" in capsys.readouterr().err


def test_runner_args_run_isolated_from_other_python_installations():
    assert bundle.runner_args("polder-fusion", ["--x"]) == [
        "-I",
        "-m",
        "polder_sdk.bundle",
        "run",
        "polder-fusion",
        "--x",
    ]


def test_the_runner_runs_an_installed_console_script_end_to_end(tmp_path):
    # pytest's own console script is installed wherever these tests run.
    done = subprocess.run(
        [sys.executable, *bundle.runner_args("pytest", ["--version"])],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    assert "pytest" in done.stdout + done.stderr


def test_the_runner_calls_a_script_whose_entry_point_is_the_target(fake_script):
    argv = ["run", "--target", "fake_console_target:main", "polder-fake", "--x"]
    assert bundle.main(argv) == 7

    import fake_console_target  # the module the fixture wrote

    assert fake_console_target.seen == [["polder-fake", "--x"]]


def test_the_runner_refuses_a_script_with_another_entry_point(fake_script, capsys):
    """run-all passes the manifest's entrypoints.server: a script that runs other code fails."""
    assert bundle.main(["run", "--target", "other_module:main", "polder-fake"]) == 2
    assert "does not run other_module:main" in capsys.readouterr().err
    assert "fake_console_target" not in sys.modules


def test_the_runner_refuses_a_script_several_packages_provide(monkeypatch, capsys):
    entries = [
        EntryPoint(name="polder-twice", value="a_module:main", group="console_scripts"),
        EntryPoint(name="polder-twice", value="a_module:main", group="console_scripts"),
    ]
    monkeypatch.setattr(bundle, "entry_points", lambda *, group, name: entries)
    assert bundle.main(["run", "--target", "a_module:main", "polder-twice"]) == 2
    assert "2 installed packages provide" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["run", "--target"], ["run", "--target", "m:f"]])
def test_the_target_option_needs_a_target_and_a_name(argv, capsys):
    assert bundle.main(argv) == 2
    assert "usage" in capsys.readouterr().err


def test_runner_args_pass_the_target_before_the_name():
    assert bundle.runner_args("polder-wiki", ["--x"], target="wiki.cli:main") == [
        "-I",
        "-m",
        "polder_sdk.bundle",
        "run",
        "--target",
        "wiki.cli:main",
        "polder-wiki",
        "--x",
    ]
