"""Tests for the setup jobs run-all runs for the setup wizard (tools/setup_jobs.py, #48).

Offline: no job downloads anything. The download step of a job runs a stand-in for
``download-models.py`` written by the test into a temporary tools folder; the data directory and
the installation are temporary folders with synthetic files.

    uv run pytest tools/tests/test_setup_jobs.py -q
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

import pytest
import yaml

import setup_jobs
from polder_sdk.profile import ProfileError
from setup_jobs import JobContext, JobError, JobPlan, JobRunner, Step

TOOLS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = TOOLS_DIR.parent
PY = (sys.executable,)

EXAMPLE = (
    "# Filesystem agent configuration (synthetic test copy).\n"
    'language: "en"\n'
    "sources:\n"
    "  roots:\n"
    '    - key: "corpus"\n'
    '      path: "${POLDER_FILESYSTEM_ROOT:-../../examples/corpus}"\n'
    "      enabled: true\n"
    "  exclude_patterns:\n"
    '    - "*.tmp"\n'
)


@pytest.fixture
def install(tmp_path) -> Path:
    """A synthetic installation: profiles, the filesystem example, and a tools folder."""
    root = tmp_path / "polder"
    (root / "profiles").mkdir(parents=True)
    (root / "profiles" / "cpu-16gb.yaml").write_text("id: cpu-16gb\n", encoding="utf-8")
    example = root / "agents" / "filesystem" / "config.example.yaml"
    example.parent.mkdir(parents=True)
    example.write_bytes(EXAMPLE.encode("utf-8"))
    (root / "tools").mkdir()
    return root


def _ctx(root: Path, **overrides: Any) -> JobContext:
    values: dict[str, Any] = {
        "root": root,
        "python": PY,
        "profiles": lambda: ["cpu-16gb", "strix-halo-128gb", "ingest-box"],
        "role": lambda profile: "ingest" if profile == "ingest-box" else "serving",
    }
    values.update(overrides)
    return JobContext(**values)


def _zip(path: Path) -> Path:
    import zipfile

    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("manifest.json", "{}")
    return path


# ---------------------------------------------------------------------------
# Validation and argv per kind
# ---------------------------------------------------------------------------


def test_an_unknown_kind_is_refused(install):
    with pytest.raises(JobError, match="unknown job kind"):
        setup_jobs.plan_job("rm-rf", {}, _ctx(install))


@pytest.mark.parametrize(
    ("kind", "args"),
    [
        ("hardware", {"extra": 1}),
        ("download-models", {"profile": "cpu-16gb", "accept_licenses": [], "path": "x"}),
        ("download-models", {}),
        ("download-models", {"profile": 7}),
        ("download-models", {"profile": "cpu-16gb", "accept_licenses": "MIT"}),
        ("download-models", {"profile": "cpu-16gb", "accept_licenses": ["--no-proxy"]}),
        ("download-models", {"profile": "cpu-16gb", "accept_licenses": ["a b"]}),
        ("import-pack", {"profile": "cpu-16gb"}),
        ("filesystem-root", {}),
    ],
    ids=[
        "hardware-extra",
        "download-extra",
        "download-no-profile",
        "download-profile-not-text",
        "licenses-not-list",
        "license-option",
        "license-space",
        "pack-no-path",
        "root-no-path",
    ],
)
def test_invalid_args_are_refused(install, kind, args):
    with pytest.raises(JobError):
        setup_jobs.plan_job(kind, args, _ctx(install))


@pytest.mark.parametrize("profile", ["no-such-profile", "../cpu-16gb", "cpu-16gb.yaml", ""])
def test_a_profile_that_is_not_in_profiles_is_refused(install, profile):
    with pytest.raises(JobError, match="profile"):
        setup_jobs.plan_job(
            "download-models", {"profile": profile, "accept_licenses": []}, _ctx(install)
        )


def test_hardware_runs_the_selection_step(install):
    plan = setup_jobs.plan_job("hardware", {}, _ctx(install))

    assert [s.name for s in plan.steps] == ["hardware"]
    assert plan.steps[0].argv == (*PY, str(install / "tools" / "setup_jobs.py"), "hardware")


def test_hardware_asks_the_installed_llama_server(install, tmp_path):
    server = tmp_path / "llama-server"
    plan = setup_jobs.plan_job("hardware", {}, _ctx(install, llama_server=lambda: server))

    assert plan.steps[0].argv[-2:] == ("--with-llama", str(server))


def test_download_downloads_then_creates_the_configs_then_records(install):
    plan = setup_jobs.plan_job(
        "download-models",
        {"profile": "cpu-16gb", "accept_licenses": ["CC-BY-NC-4.0", "some-model.v2"]},
        _ctx(install),
    )

    assert [s.name for s in plan.steps] == ["download", "configs", "record"]
    tools = install / "tools"
    assert plan.steps[0].argv == (
        *PY,
        str(tools / "download-models.py"),
        "download",
        "--profile",
        "cpu-16gb",
        "--progress",
        "json",
        "--accept-license",
        "CC-BY-NC-4.0",
        "--accept-license",
        "some-model.v2",
    )
    assert plan.steps[1].argv == (*PY, str(tools / "setup_jobs.py"), "configs")
    assert plan.steps[2].argv == (
        *PY,
        "-m",
        "polder_sdk.profile",
        "record",
        "cpu-16gb",
        "--chosen",
        "explicit",
    )
    assert plan.result == {"profile": "cpu-16gb", "recorded": True}


def test_import_pack_verifies_the_profile_before_it_records(install, tmp_path):
    pack = _zip(tmp_path / "Models.ZIP")

    plan = setup_jobs.plan_job(
        "import-pack", {"profile": "cpu-16gb", "path": str(pack)}, _ctx(install)
    )

    assert [s.name for s in plan.steps] == ["check", "import", "verify", "configs", "record"]
    tools = install / "tools"
    assert plan.steps[0].argv == (*PY, str(tools / "setup_jobs.py"), "check-pack", str(pack))
    assert plan.steps[1].argv == (
        *PY,
        str(tools / "model-pack.py"),
        "import",
        str(pack),
        "--progress",
        "json",
    )
    assert plan.steps[2].argv == (
        *PY,
        str(tools / "download-models.py"),
        "verify",
        "--profile",
        "cpu-16gb",
    )


@pytest.mark.parametrize(
    "path",
    [
        "\\\\server\\share\\models.zip",
        "\\\\?\\UNC\\server\\share\\models.zip",
        "//server/share/models.zip",
    ],
    ids=["unc", "long-unc", "forward-slashes"],
)
def test_a_pack_on_a_network_share_is_refused(install, path):
    with pytest.raises(JobError, match="network"):
        setup_jobs.plan_job("import-pack", {"profile": "cpu-16gb", "path": path}, _ctx(install))


def test_a_relative_pack_path_is_refused(install):
    with pytest.raises(JobError, match="absolute"):
        setup_jobs.plan_job(
            "import-pack", {"profile": "cpu-16gb", "path": "models.zip"}, _ctx(install)
        )


def test_a_pack_that_is_not_a_zip_is_refused(install, tmp_path):
    other = tmp_path / "models.tar"
    other.write_bytes(b"x")

    with pytest.raises(JobError, match=r"\.zip"):
        setup_jobs.plan_job(
            "import-pack", {"profile": "cpu-16gb", "path": str(other)}, _ctx(install)
        )


def test_a_missing_pack_is_refused_by_the_jobs_first_step(tmp_path):
    with pytest.raises(JobError, match="does not exist"):
        setup_jobs.check_pack(str(tmp_path / "gone.zip"))


def test_a_local_pack_passes_the_check(tmp_path):
    setup_jobs.check_pack(str(_zip(tmp_path / "models.zip")))


def test_a_missing_folder_is_refused_by_the_jobs_step(tmp_path):
    with pytest.raises(JobError, match="does not exist"):
        setup_jobs.check_folder(str(tmp_path / "gone"))


def test_a_file_is_no_folder(tmp_path):
    file = tmp_path / "notes.txt"
    file.write_text("x", encoding="utf-8")

    with pytest.raises(JobError, match="not a folder"):
        setup_jobs.check_folder(str(file))


def test_a_local_folder_passes_the_check_without_a_warning(tmp_path):
    assert setup_jobs.check_folder(str(tmp_path)) == []


SHARE = "\\\\fileserver.example.test\\team\\documents"
WEBDAV = "\\\\files.example.test@SSL@443\\dav\\documents"


def test_a_local_link_to_a_share_is_caught_after_resolving(tmp_path, monkeypatch):
    pack = _zip(tmp_path / "models.zip")
    monkeypatch.setattr(setup_jobs, "_resolved", lambda path: SHARE + "\\models.zip")

    with pytest.raises(JobError, match="network share"):
        setup_jobs.check_pack(str(pack))
    warnings = setup_jobs.check_folder(str(tmp_path))
    assert len(warnings) == 1
    assert "network share" in warnings[0]


def test_a_local_link_to_webdav_is_refused_after_resolving(tmp_path, monkeypatch):
    monkeypatch.setattr(setup_jobs, "_resolved", lambda path: WEBDAV)

    with pytest.raises(JobError, match="WebDAV"):
        setup_jobs.check_folder(str(tmp_path))


@pytest.mark.parametrize(
    "folder",
    [
        WEBDAV,
        "\\\\files.example.test@80\\dav\\documents",
        "\\\\?\\UNC\\files.example.test@SSL\\dav\\documents",
        "//files.example.test@SSL/dav/documents",
    ],
    ids=["ssl", "port", "long-unc", "forward-slashes"],
)
def test_webdav_addresses_are_refused_for_packs_and_folders(install, folder):
    pack = folder + "\\models.zip"
    with pytest.raises(JobError, match="WebDAV"):
        setup_jobs.plan_job("import-pack", {"profile": "cpu-16gb", "path": pack}, _ctx(install))
    with pytest.raises(JobError, match="WebDAV"):
        setup_jobs.plan_job("filesystem-root", {"path": folder}, _ctx(install))


@pytest.mark.parametrize(
    "path",
    ["\\\\.\\pipe\\models.zip", "\\\\?\\GLOBALROOT\\Device\\x\\models.zip", "//./COM1/models.zip"],
    ids=["pipe", "globalroot", "forward-slashes"],
)
def test_device_paths_are_refused(install, path):
    with pytest.raises(JobError, match="device path"):
        setup_jobs.plan_job("import-pack", {"profile": "cpu-16gb", "path": path}, _ctx(install))
    with pytest.raises(JobError, match="device path"):
        setup_jobs.plan_job("filesystem-root", {"path": path}, _ctx(install))


def test_path_kinds():
    kind, local = setup_jobs.path_kind, setup_jobs.PathKind("local")
    assert kind("\\\\?\\C:\\packs\\models.zip") == local  # hygiene: allow
    assert kind("\\\\?\\UNC\\server\\share") == setup_jobs.PathKind("unc", "server")
    assert kind("\\\\server\\share") == setup_jobs.PathKind("unc", "server")
    assert kind("\\\\.\\C:\\x") == setup_jobs.PathKind("device")  # hygiene: allow
    assert kind("/home/example/x") == local


def test_planning_never_touches_the_file_system(install, monkeypatch):
    def touched(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("planning must not touch the file system")

    ctx = _ctx(install)
    windows_pack = "C:\\packs\\models.zip"  # hygiene: allow
    local = windows_pack if sys.platform == "win32" else "/packs/models.zip"
    for name in ("exists", "is_dir", "is_file", "resolve", "stat"):
        monkeypatch.setattr(Path, name, touched)

    plan = setup_jobs.plan_job("filesystem-root", {"path": "//fileserver.example.test/x"}, ctx)
    assert plan.warnings
    assert setup_jobs.plan_job("import-pack", {"profile": "cpu-16gb", "path": local}, ctx)


def test_a_profile_that_only_indexes_is_refused(install, tmp_path):
    message = "this profile only indexes; set it up with tools/setup.py"
    with pytest.raises(JobError, match=message):
        setup_jobs.plan_job(
            "download-models", {"profile": "ingest-box", "accept_licenses": []}, _ctx(install)
        )
    pack = str(_zip(tmp_path / "models.zip"))
    with pytest.raises(JobError, match=message):
        setup_jobs.plan_job("import-pack", {"profile": "ingest-box", "path": pack}, _ctx(install))


def test_an_unreadable_profile_is_refused(install):
    def broken(profile: str) -> str:
        raise ProfileError(f"profiles/{profile}.yaml is not valid")

    with pytest.raises(JobError, match="not valid"):
        setup_jobs.plan_job(
            "download-models",
            {"profile": "cpu-16gb", "accept_licenses": []},
            _ctx(install, role=broken),
        )


@pytest.mark.parametrize("path", ["documents", "", "C:documents"])
def test_a_relative_folder_is_refused(install, path):
    with pytest.raises(JobError):
        setup_jobs.plan_job("filesystem-root", {"path": path}, _ctx(install))


def test_a_folder_with_a_variable_reference_is_refused(install, tmp_path):
    folder = tmp_path / "${HOME}"
    folder.mkdir()

    with pytest.raises(JobError, match=r"\$\{"):
        setup_jobs.plan_job("filesystem-root", {"path": str(folder)}, _ctx(install))


def test_a_local_folder_is_set_without_a_warning(install, tmp_path):
    folder = tmp_path / "Documents"
    folder.mkdir()

    plan = setup_jobs.plan_job("filesystem-root", {"path": str(folder)}, _ctx(install))

    assert plan.warnings == ()
    assert plan.steps[0].argv == (
        *PY,
        str(install / "tools" / "setup_jobs.py"),
        "filesystem-root",
        str(folder),
    )


def test_a_folder_on_a_network_share_is_allowed_with_a_warning(install):
    # Forward slashes: an absolute path on every OS (with backslashes only on Windows).
    share = "//fileserver.example.test/team/documents"

    plan = setup_jobs.plan_job("filesystem-root", {"path": share}, _ctx(install))

    assert len(plan.warnings) == 1
    assert "network" in plan.warnings[0]


def test_unc_detection():
    assert setup_jobs.is_unc("\\\\server\\share")
    assert setup_jobs.is_unc("\\\\?\\UNC\\server\\share")
    assert setup_jobs.is_unc("//server/share")
    assert not setup_jobs.is_unc("C:\\Users\\example\\Documents")  # hygiene: allow
    assert not setup_jobs.is_unc("/home/example/documents")


# ---------------------------------------------------------------------------
# The filesystem root: only an untouched config is rewritten
# ---------------------------------------------------------------------------


def _root_of(text: str) -> Any:
    return yaml.safe_load(text)["sources"]["roots"][0]["path"]


def test_set_root_changes_only_the_path_of_the_first_root():
    folder = 'C:\\Users\\example\\Documents\\Team "A"'  # hygiene: allow

    text = setup_jobs.set_root(EXAMPLE, folder)

    assert _root_of(text) == folder
    assert text.splitlines()[:5] == EXAMPLE.splitlines()[:5]
    assert text.splitlines()[6:] == EXAMPLE.splitlines()[6:]


def test_set_root_works_on_the_shipped_example():
    shipped = (REPO_ROOT / "agents" / "filesystem" / "config.example.yaml").read_text(
        encoding="utf-8"
    )

    assert _root_of(setup_jobs.set_root(shipped, "/srv/documents")) == "/srv/documents"


def test_an_untouched_config_gets_the_new_root(install, tmp_path):
    target = tmp_path / "config.yaml"
    target.write_bytes(EXAMPLE.encode("utf-8"))
    example = install / "agents" / "filesystem" / "config.example.yaml"

    result = setup_jobs.write_root(target, example, "/srv/documents")

    assert _root_of(target.read_text(encoding="utf-8")) == "/srv/documents"
    assert result == {"config": str(target), "root": "/srv/documents"}


def test_a_root_set_by_the_job_may_be_set_again(install, tmp_path):
    target = tmp_path / "config.yaml"
    example = install / "agents" / "filesystem" / "config.example.yaml"
    target.write_text(setup_jobs.set_root(EXAMPLE, "/srv/first"), encoding="utf-8")

    setup_jobs.write_root(target, example, "/srv/second")

    assert _root_of(target.read_text(encoding="utf-8")) == "/srv/second"


def test_a_missing_config_is_created_with_the_root(install, tmp_path):
    target = tmp_path / "config" / "agents" / "filesystem" / "config.yaml"
    example = install / "agents" / "filesystem" / "config.example.yaml"

    setup_jobs.write_root(target, example, "/srv/documents")

    assert _root_of(target.read_text(encoding="utf-8")) == "/srv/documents"


def test_an_edited_config_is_left_alone_with_instructions(install, tmp_path):
    target = tmp_path / "config.yaml"
    edited = EXAMPLE.replace('language: "en"', 'language: "nl"')
    target.write_text(edited, encoding="utf-8")
    example = install / "agents" / "filesystem" / "config.example.yaml"

    with pytest.raises(JobError) as refused:
        setup_jobs.write_root(target, example, "/srv/documents")

    assert target.read_text(encoding="utf-8") == edited
    message = str(refused.value)
    assert str(target) in message
    assert "sources.roots" in message


def test_crlf_line_ends_still_count_as_untouched(install, tmp_path):
    target = tmp_path / "config.yaml"
    target.write_bytes(EXAMPLE.replace("\n", "\r\n").encode("utf-8"))
    example = install / "agents" / "filesystem" / "config.example.yaml"

    setup_jobs.write_root(target, example, "/srv/documents")

    assert _root_of(target.read_text(encoding="utf-8")) == "/srv/documents"


def test_the_root_state_says_whether_the_job_may_rewrite():
    example = EXAMPLE.encode("utf-8")

    assert setup_jobs.root_state(None, example) == ("missing", None)
    assert setup_jobs.root_state(example, example) == (
        "sample",
        "${POLDER_FILESYSTEM_ROOT:-../../examples/corpus}",
    )
    own = setup_jobs.set_root(EXAMPLE, "/srv/documents").encode("utf-8")
    assert setup_jobs.root_state(own, example) == ("set", "/srv/documents")
    edited = own.replace(b'language: "en"', b'language: "nl"')
    assert setup_jobs.root_state(edited, example) == ("edited", "/srv/documents")
    assert setup_jobs.root_state(b"\xff not yaml: [", example) == ("edited", None)


# The examples earlier releases shipped (beta.1 and beta.2 the same bytes at both tags), which
# setup copied and updates keep (#308). The fixtures are those files as released.
FIXTURES = Path(__file__).resolve().parent / "fixtures"
EARLIER_FILES = {
    "beta2": FIXTURES / "filesystem-config.example.beta2.yaml",
    "beta3": FIXTURES / "filesystem-config.example.beta3.yaml",
    "beta4": FIXTURES / "filesystem-config.example.beta4.yaml",
    "rc1": FIXTURES / "filesystem-config.example.rc1.yaml",
    "0.1.0": FIXTURES / "filesystem-config.example.0.1.0.yaml",
    "0.1.1": FIXTURES / "filesystem-config.example.0.1.1.yaml",
}
SAMPLE_PATH = "${POLDER_FILESYSTEM_ROOT:-../../examples/corpus}"


@pytest.fixture(params=sorted(EARLIER_FILES))
def earlier(request) -> str:
    """The example of one earlier release, as released."""
    return EARLIER_FILES[request.param].read_bytes().decode("utf-8")


def _crlf(text: str) -> str:
    return text.replace("\n", "\r\n")


def test_every_fixture_is_a_pinned_earlier_example_and_every_pin_has_a_fixture():
    digests = {hashlib.sha256(path.read_bytes()).hexdigest() for path in EARLIER_FILES.values()}
    assert digests == setup_jobs._EARLIER_EXAMPLE_SHA256


def test_an_update_from_any_release_replaces_the_shipped_example(tmp_path, earlier):
    """The real example of this checkout takes the place of every released one (#308, #383)."""
    shipped = REPO_ROOT / "agents" / "filesystem" / "config.example.yaml"
    assert hashlib.sha256(shipped.read_bytes()).hexdigest() not in (
        setup_jobs._EARLIER_EXAMPLE_SHA256
    )
    target = tmp_path / "config.yaml"
    target.write_bytes(setup_jobs.set_root(earlier, "/srv/first").encode("utf-8"))

    setup_jobs.write_root(target, shipped, "/srv/documents")

    expected = setup_jobs.set_root(shipped.read_bytes().decode("utf-8"), "/srv/documents")
    assert target.read_text(encoding="utf-8") == expected


def test_an_earlier_example_has_the_sample_root_line(earlier):
    assert setup_jobs._EARLIER_EXAMPLE_ROOT_LINE in earlier


@pytest.mark.parametrize("ends", [str, _crlf], ids=["lf", "crlf"])
def test_an_untouched_earlier_example_is_the_sample(earlier, ends):
    current = EXAMPLE.encode("utf-8")

    state = setup_jobs.root_state(ends(earlier).encode("utf-8"), current)

    assert state == ("sample", SAMPLE_PATH)


@pytest.mark.parametrize("ends", [str, _crlf], ids=["lf", "crlf"])
def test_an_earlier_example_with_a_set_folder_is_set(earlier, ends):
    own = ends(setup_jobs.set_root(earlier, "/srv/documents")).encode("utf-8")

    assert setup_jobs.root_state(own, EXAMPLE.encode("utf-8")) == ("set", "/srv/documents")


@pytest.mark.parametrize("folder", [None, "/srv/first"], ids=["sample", "set"])
@pytest.mark.parametrize("ends", [str, _crlf], ids=["lf", "crlf"])
def test_an_earlier_example_is_replaced_by_the_current_one(
    install, tmp_path, folder, ends, earlier
):
    target = tmp_path / "config.yaml"
    old = earlier if folder is None else setup_jobs.set_root(earlier, folder)
    target.write_bytes(ends(old).encode("utf-8"))
    example = install / "agents" / "filesystem" / "config.example.yaml"

    setup_jobs.write_root(target, example, "/srv/documents")

    assert target.read_text(encoding="utf-8") == setup_jobs.set_root(EXAMPLE, "/srv/documents")


def _set(text: str) -> str:
    return setup_jobs.set_root(text, "/srv/documents")


@pytest.mark.parametrize(
    "change",
    [
        lambda t: t.replace('language: "en"', 'language: "nl"'),
        lambda t: _set(t).replace('language: "en"', 'language: "nl"'),
        # A comment on the root line: not what the job writes.
        lambda t: t.replace(
            setup_jobs._EARLIER_EXAMPLE_ROOT_LINE,
            '      path: "/srv/documents"  # mine\n',
        ),
        lambda t: t + "\n",
        lambda t: t[:-1],
        # A by-hand edit saved with CRLF line ends (PowerShell's Set-Content writes CRLF).
        lambda t: _crlf(t.replace('language: "en"', 'language: "nl"')),
    ],
    ids=[
        "language",
        "set-and-language",
        "root-comment",
        "extra-newline",
        "no-final-newline",
        "crlf-edit",
    ],
)
def test_an_earlier_example_with_any_other_change_is_edited(install, tmp_path, change, earlier):
    changed = change(earlier)
    assert changed != earlier
    raw = changed.encode("utf-8")
    target = tmp_path / "config.yaml"
    target.write_bytes(raw)
    example = install / "agents" / "filesystem" / "config.example.yaml"

    assert setup_jobs.root_state(raw, example.read_bytes())[0] == "edited"
    with pytest.raises(JobError):
        setup_jobs.write_root(target, example, "/srv/other")
    assert target.read_bytes() == raw


# ---------------------------------------------------------------------------
# Derived setup status
# ---------------------------------------------------------------------------


def _record(data: Path, profile: str = "cpu-16gb") -> None:
    data.mkdir(parents=True, exist_ok=True)
    (data / "state.json").write_text(
        json.dumps({"profile": {"id": profile, "chosen": "explicit"}}), encoding="utf-8"
    )


def _status(install: Path, data: Path, present: bool = True) -> dict[str, Any]:
    return setup_jobs.setup_status(
        install,
        {"POLDER_DATA_DIR": str(data)},
        tools_dir=TOOLS_DIR,
        models_present=lambda profile: present,
    )


def test_a_fresh_install_has_nothing(install, tmp_path):
    status = _status(install, tmp_path / "data")

    assert status == {
        "state": "models-missing",
        "profile": None,
        "models": "missing",
        "configs": False,
        "filesystem_root": {"state": "missing", "path": None},
        "index_started": False,
        "start_menu_shortcut": False,
    }


def test_the_status_names_the_missing_models_of_the_recorded_profile(
    install, tmp_path, monkeypatch
):
    # #422: an update gave the recorded profile a model that is not on disk.
    data = tmp_path / "data"
    _record(data, "apple-silicon-32gb")
    asked: list[str] = []

    def missing(tools: Path, profile: str) -> list[str]:
        asked.append(profile)
        return [f"model-{n}.gguf" for n in range(setup_jobs.MAX_MISSING_MODELS + 2)]

    monkeypatch.setattr(setup_jobs, "missing_model_files", missing)

    status = setup_jobs.setup_status(install, {"POLDER_DATA_DIR": str(data)}, tools_dir=TOOLS_DIR)

    assert asked == ["apple-silicon-32gb"]
    assert (status["state"], status["profile"], status["models"]) == (
        "models-missing",
        "apple-silicon-32gb",
        "missing",
    )
    assert status["missing_models"] == [
        f"model-{n}.gguf" for n in range(setup_jobs.MAX_MISSING_MODELS)
    ]


def test_the_status_lists_no_missing_models_when_all_are_there(install, tmp_path, monkeypatch):
    data = tmp_path / "data"
    _record(data)
    monkeypatch.setattr(setup_jobs, "missing_model_files", lambda tools, profile: [])

    status = setup_jobs.setup_status(install, {"POLDER_DATA_DIR": str(data)}, tools_dir=TOOLS_DIR)

    assert status["models"] == "verified"
    assert "missing_models" not in status


def test_missing_model_files_names_gguf_files_and_snapshots(tmp_path, monkeypatch):
    present = tmp_path / "present.gguf"
    present.write_bytes(b"x")
    entries = [
        types.SimpleNamespace(kind="gguf", target_path=present, filename="", name="a"),
        types.SimpleNamespace(
            kind="gguf", target_path=tmp_path / "Model-9B.gguf", filename="", name="b"
        ),
        types.SimpleNamespace(kind="hf", repo_id="example/tokenizer", name="c"),
        types.SimpleNamespace(kind="hf", repo_id="example/cached", name="d"),
        types.SimpleNamespace(kind="ollama", name="e"),
    ]
    tool = types.SimpleNamespace(
        models_location=lambda: None,
        use_models_location=lambda models_dir: None,
        load_entries=lambda path, models_dir=None: entries,
        select_entries=lambda all_entries, profile: all_entries,
        hf_snapshot_present=lambda entry: entry.repo_id == "example/cached",
    )
    monkeypatch.setattr(setup_jobs, "_load_tool", lambda tools, filename, name: tool)

    assert setup_jobs.missing_model_files(TOOLS_DIR, "p") == [
        "Model-9B.gguf",
        "example/tokenizer",
    ]
    assert setup_jobs.installed_models_present(TOOLS_DIR, "p") is False


def test_index_started_follows_the_marker_run_all_writes(install, tmp_path):
    data = tmp_path / "data"
    _record(data)
    marker = data / "index-state.json"

    assert _status(install, data)["index_started"] is False
    marker.write_text(json.dumps({"index_started_at": "2026-11-25T10:00:00+01:00"}), "utf-8")
    assert _status(install, data)["index_started"] is True


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        "{}",
        '{"index_started_at": ""}',
        '{"index_started_at": 5}',
        '{"index_started_at": "yesterday"}',
        # A terminal escape sequence after a valid time is not a time.
        json.dumps({"index_started_at": "2026-11-25T10:00:00\x1b[2J"}),
        # A valid time in a file larger than run-all ever writes: not read at all.
        json.dumps({"index_started_at": "2026-11-25T10:00:00+01:00", "pad": "x" * 5000}),
    ],
)
def test_a_marker_without_a_start_time_is_no_index_run(install, tmp_path, content):
    data = tmp_path / "data"
    _record(data)
    (data / "index-state.json").write_text(content, encoding="utf-8")

    status = _status(install, data)

    assert status["index_started"] is False
    assert "problem" not in status


def test_a_marker_that_is_a_folder_is_no_index_run(install, tmp_path):
    data = tmp_path / "data"
    _record(data)
    (data / "index-state.json").mkdir()

    status = _status(install, data)

    assert status["index_started"] is False
    assert "problem" not in status


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are POSIX")
def test_a_marker_that_is_a_pipe_is_never_opened(install, tmp_path):
    data = tmp_path / "data"
    _record(data)
    os.mkfifo(data / "index-state.json")  # opening it to read would block

    assert _status(install, data)["index_started"] is False


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="POSIX modes; root reads anything"
)
def test_an_unreadable_marker_is_no_index_run_and_a_problem(install, tmp_path):
    data = tmp_path / "data"
    _record(data)
    marker = data / "index-state.json"
    marker.write_text(json.dumps({"index_started_at": "2026-11-25T10:00:00"}), "utf-8")
    marker.chmod(0)
    try:
        status = _status(install, data)
    finally:
        marker.chmod(0o600)

    assert status["index_started"] is False
    assert "index state:" in status["problem"]


def test_a_recorded_profile_without_its_models_is_models_missing(install, tmp_path):
    data = tmp_path / "data"
    _record(data)

    status = _status(install, data, present=False)

    assert (status["state"], status["profile"], status["models"]) == (
        "models-missing",
        "cpu-16gb",
        "missing",
    )


def test_models_without_configs_is_configs_missing_then_ready(install, tmp_path):
    data = tmp_path / "data"
    _record(data)

    assert _status(install, data)["state"] == "configs-missing"

    config = data / "config"
    (config / "agents" / "filesystem").mkdir(parents=True)
    (config / "polder.yaml").write_text("api: {}\n", encoding="utf-8")
    (config / "agents" / "filesystem" / "config.yaml").write_bytes(EXAMPLE.encode("utf-8"))
    status = _status(install, data)

    assert status["state"] == "ready"
    assert status["configs"] is True
    assert status["filesystem_root"] == {
        "state": "sample",
        "path": os.path.normpath(install / "examples" / "corpus"),
    }


def _sample_status(install: Path, env: dict[str, str], *, in_data_dir: bool) -> dict[str, Any]:
    """The status of an installation whose filesystem config is the untouched example."""
    if in_data_dir:
        data = Path(env["POLDER_DATA_DIR"])
        target = data / "config" / "agents" / "filesystem" / "config.yaml"
    else:
        target = install / "agents" / "filesystem" / "config.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(EXAMPLE.encode("utf-8"))
    return setup_jobs.setup_status(
        install, env, tools_dir=TOOLS_DIR, models_present=lambda profile: True
    )["filesystem_root"]


def test_sample_root_without_variable_is_the_sample_corpus(install):
    base = install / "agents" / "filesystem"

    shown = setup_jobs.sample_root("${POLDER_FILESYSTEM_ROOT:-../../examples/corpus}", {}, base)

    assert shown == os.path.normpath(install / "examples" / "corpus")
    assert Path(shown).parts[-2:] == ("examples", "corpus")


def test_sample_root_with_variable_is_that_folder(install, tmp_path):
    folder = tmp_path / "my documents"
    env = {"POLDER_DATA_DIR": str(tmp_path / "data"), "POLDER_FILESYSTEM_ROOT": str(folder)}

    shown = setup_jobs.sample_root(
        "${POLDER_FILESYSTEM_ROOT:-../../examples/corpus}", env, install / "agents" / "filesystem"
    )
    status = _sample_status(install, env, in_data_dir=True)

    assert shown == os.path.normpath(folder)
    assert status == {"state": "sample", "path": os.path.normpath(folder), "from_env": True}


def test_sample_root_with_an_empty_variable_falls_back(install, tmp_path):
    env = {"POLDER_DATA_DIR": str(tmp_path / "data"), "POLDER_FILESYSTEM_ROOT": ""}

    status = _sample_status(install, env, in_data_dir=True)

    assert status == {"state": "sample", "path": os.path.normpath(install / "examples" / "corpus")}


def test_a_blank_variable_is_set_like_the_agent_takes_it(install, tmp_path):
    # The agent indexes a blank value as given, so the wizard must not call it the sample.
    env = {"POLDER_DATA_DIR": str(tmp_path / "data"), "POLDER_FILESYSTEM_ROOT": "   "}

    status = _sample_status(install, env, in_data_dir=True)

    assert status == {"state": "sample", "path": None, "from_env": True}


@pytest.mark.parametrize("in_data_dir", [False, True])
def test_a_relative_variable_resolves_against_the_agent_folder(install, tmp_path, in_data_dir):
    env = {"POLDER_FILESYSTEM_ROOT": "docs/team"}
    if in_data_dir:
        env["POLDER_DATA_DIR"] = str(tmp_path / "data")

    status = _sample_status(install, env, in_data_dir=in_data_dir)

    expected = os.path.normpath(install / "agents" / "filesystem" / "docs" / "team")
    assert status == {"state": "sample", "path": expected, "from_env": True}


@pytest.mark.parametrize("path", ["${HOME}/x", "${POLDER_FILESYSTEM_API_KEY}"])
def test_sample_root_expands_only_the_documented_variable(install, path):
    env = {
        "HOME": "/home/example",
        "POLDER_FILESYSTEM_API_KEY": "not-a-real-value",
        "POLDER_FILESYSTEM_ROOT": "/srv/documents",
    }

    assert setup_jobs.sample_root(path, env, install / "agents" / "filesystem") is None


def test_sample_root_gives_none_without_a_usable_path(install):
    base = install / "agents" / "filesystem"

    assert setup_jobs.sample_root(None, {}, base) is None
    assert setup_jobs.sample_root("${POLDER_FILESYSTEM_ROOT:-}", {}, base) is None
    assert setup_jobs.sample_root("$${HOME}", {}, base) is None


def test_an_edited_root_is_never_expanded(install, tmp_path):
    data = tmp_path / "data"
    target = data / "config" / "agents" / "filesystem" / "config.yaml"
    target.parent.mkdir(parents=True)
    edited = EXAMPLE.replace("../../examples/corpus", "x").replace('"en"', '"nl"')
    target.write_text(edited, encoding="utf-8")
    env = {"POLDER_DATA_DIR": str(data), "POLDER_FILESYSTEM_ROOT": str(tmp_path / "other")}

    status = setup_jobs.setup_status(
        install, env, tools_dir=TOOLS_DIR, models_present=lambda profile: True
    )

    assert status["filesystem_root"]["state"] == "edited"
    assert status["filesystem_root"]["path"] == "${POLDER_FILESYSTEM_ROOT:-x}"
    assert "from_env" not in status["filesystem_root"]


def test_a_broken_state_file_is_reported_not_raised(install, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "state.json").write_text("{not json", encoding="utf-8")

    status = _status(install, data)

    assert status["state"] == "models-missing"
    assert status["profile"] is None
    assert "state.json" in status["problem"]


# ---------------------------------------------------------------------------
# The job runner
# ---------------------------------------------------------------------------


def _script(tmp_path: Path, name: str, body: str) -> str:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return str(path)


def _runner(tmp_path: Path, plans: dict[str, JobPlan], **kw: Any) -> JobRunner:
    def planner(kind: str, args: dict[str, Any]) -> JobPlan:
        if kind not in plans:
            raise JobError(f"unknown job kind {kind!r}")
        return plans[kind]

    return JobRunner(planner, cwd=tmp_path, new_group=False, log=lambda line: None, **kw)


def _wait(runner: JobRunner, job_id: str, timeout_s: float = 30.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while True:
        status, job = runner.get(job_id)
        assert status == 200
        if job["state"] != "running":
            return job
        if time.monotonic() > deadline:
            raise AssertionError(f"job {job_id} still runs: {job}")
        time.sleep(0.05)


def _wait_for_file(path: Path, timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not path.exists():
        if time.monotonic() > deadline:
            raise AssertionError(f"{path} did not appear")
        time.sleep(0.05)


PROGRESS = (
    "import json, sys\n"
    "event = {'model': 'm', 'file': 'f.gguf', 'phase': 'download', 'bytes': 5, 'total': 10,\n"
    "         'rate': 2.5, 'eta': 2, 'secret_extra': 'x' * 20}\n"
    "print(json.dumps(event), flush=True)\n"
    "print('[download] m: a human line', file=sys.stderr, flush=True)\n"
)


def test_a_job_runs_its_steps_reports_progress_and_succeeds(tmp_path):
    marker = tmp_path / "second-ran"
    first = _script(tmp_path, "first.py", PROGRESS)
    second = _script(
        tmp_path,
        "second.py",
        f"import json, pathlib\npathlib.Path({str(marker)!r}).write_text('x')\n"
        "print(json.dumps({'result': {'answer': 42}}))\n",
    )
    plan = JobPlan(
        "demo",
        (Step("download", (*PY, first)), Step("finish", (*PY, second))),
        warnings=("a warning",),
    )
    runner = _runner(tmp_path, {"demo": plan})

    status, body = runner.submit("demo", {})
    assert status == 202
    assert body == {"id": body["id"], "kind": "demo", "state": "running"}
    job = _wait(runner, body["id"])

    assert job["state"] == "succeeded", job
    assert job["error"] is None
    assert job["result"] == {"answer": 42, "warnings": ["a warning"]}
    assert marker.exists()
    assert set(job) == {
        "id",
        "kind",
        "state",
        "progress",
        "result",
        "error",
        "started_at",
        "ended_at",
    }
    assert job["started_at"]
    assert job["ended_at"]
    # The last progress event of the download step stays; unknown fields are dropped.
    assert job["progress"]["step"] == "finish"


def test_progress_reuses_the_download_event_fields(tmp_path):
    gate = tmp_path / "go"
    wait = f"while not pathlib.Path({str(gate)!r}).exists(): time.sleep(0.05)\n"
    first = _script(tmp_path, "first.py", PROGRESS + "import pathlib, time\n" + wait)
    runner = _runner(tmp_path, {"demo": JobPlan("demo", (Step("download", (*PY, first)),))})
    _status, body = runner.submit("demo", {})
    try:
        deadline = time.monotonic() + 30
        while True:
            progress = runner.get(body["id"])[1]["progress"]
            if progress and progress.get("phase"):
                break
            assert time.monotonic() < deadline, "no progress arrived"
            time.sleep(0.05)
    finally:
        gate.write_text("x", encoding="utf-8")
    assert progress == {
        "step": "download",
        "step_index": 1,
        "steps": 1,
        "model": "m",
        "file": "f.gguf",
        "phase": "download",
        "bytes": 5,
        "total": 10,
        "rate": 2.5,
        "eta": 2,
    }
    assert _wait(runner, body["id"])["state"] == "succeeded"


def test_a_failing_step_stops_the_job_and_names_the_error(tmp_path):
    marker = tmp_path / "second-ran"
    first = _script(
        tmp_path,
        "first.py",
        "import sys\nprint('[models] ERROR: the pin does not match', file=sys.stderr)\n"
        "sys.exit(1)\n",
    )
    second = _script(
        tmp_path, "second.py", f"import pathlib\npathlib.Path({str(marker)!r}).write_text('x')\n"
    )
    plan = JobPlan("demo", (Step("download", (*PY, first)), Step("record", (*PY, second))))
    runner = _runner(tmp_path, {"demo": plan})

    job = _wait(runner, runner.submit("demo", {})[1]["id"])

    assert job["state"] == "failed"
    assert job["error"] == "download: [models] ERROR: the pin does not match"
    assert job["result"] is None
    assert not marker.exists(), "no step runs after a failure"


def test_a_step_names_its_own_error(tmp_path):
    first = _script(
        tmp_path,
        "first.py",
        "import json, sys\nprint('[setup] ERROR: an earlier line')\n"
        "print(json.dumps({'error': 'edit the file yourself'}))\nsys.exit(1)\n",
    )
    runner = _runner(tmp_path, {"demo": JobPlan("demo", (Step("root", (*PY, first)),))})

    job = _wait(runner, runner.submit("demo", {})[1]["id"])

    assert (job["state"], job["error"]) == ("failed", "root: edit the file yourself")


def test_a_step_error_with_a_code_reaches_the_job_with_its_values(tmp_path):
    """The code lets the page say the error in its language; the text stays the fallback."""
    first = _script(
        tmp_path,
        "first.py",
        "import json, sys\n"
        "print(json.dumps({'error': 'D:/x does not exist', 'code': 'folder_missing',\n"
        "    'params': {'path': 'D:/x'}}))\nsys.exit(1)\n",
    )
    runner = _runner(tmp_path, {"demo": JobPlan("demo", (Step("root", (*PY, first)),))})

    job = _wait(runner, runner.submit("demo", {})[1]["id"])

    assert (job["state"], job["error"]) == ("failed", "root: D:/x does not exist")
    assert job["error_code"] == "folder_missing"
    assert job["error_params"] == {"path": "D:/x"}


def test_a_code_that_breaks_the_rules_is_dropped_and_values_are_cleaned(tmp_path):
    first = _script(
        tmp_path,
        "first.py",
        "import json, sys\n"
        "print(json.dumps({'error': 'odd', 'code': 'Not A Code'}))\n"
        "sys.exit(1)\n",
    )
    runner = _runner(tmp_path, {"demo": JobPlan("demo", (Step("root", (*PY, first)),))})
    job = _wait(runner, runner.submit("demo", {})[1]["id"])
    assert job["error"] == "root: odd"
    assert "error_code" not in job
    assert "error_params" not in job

    many = {f"p{n}": n for n in range(20)}
    cleaned = setup_jobs.coded(
        "folder_missing",
        {"path": "x" * 5000, "Bad-Name": 1, "nested": {"a": 1}, "nan": float("nan"), **many},
    )
    assert cleaned["code"] == "folder_missing"
    params = cleaned["params"]
    assert len(params) <= setup_jobs.MAX_PARAMS
    assert params["path"] == "x" * setup_jobs.ERROR_CAP
    assert set(params) & {"Bad-Name", "nested", "nan"} == set()


def test_an_empty_step_error_does_not_lend_its_code_to_another_cause(tmp_path):
    """An empty ``error`` is no cause (_failure skips it), so its code must not label the next."""
    first = _script(
        tmp_path,
        "first.py",
        "import json, sys\n"
        "print(json.dumps({'error': '', 'code': 'folder_missing', 'params': {'path': 'D:/x'}}))\n"
        "print('ERROR: the disk is full', flush=True)\n"
        "sys.exit(1)\n",
    )
    runner = _runner(tmp_path, {"demo": JobPlan("demo", (Step("root", (*PY, first)),))})

    job = _wait(runner, runner.submit("demo", {})[1]["id"])

    assert job["state"] == "failed"
    assert "folder_missing" not in job["error"]
    assert "error_code" not in job
    assert "error_params" not in job


def test_an_error_without_a_code_has_no_code_fields(tmp_path):
    silent = _script(tmp_path, "silent.py", "import sys\nsys.exit(3)\n")
    runner = _runner(tmp_path, {"demo": JobPlan("demo", (Step("x", (*PY, silent)),))})

    job = _wait(runner, runner.submit("demo", {})[1]["id"])

    assert job["error"] == "x failed (exit code 3)"
    assert "error_code" not in job
    assert "error_params" not in job


def _failed_with(tmp_path: Path, output: str, steps: tuple[str, ...] = ()) -> str:
    """The `error` of a job whose last step prints ``output`` (Python source) and exits 1."""
    earlier = tuple(
        Step(f"step{n}", (*PY, _script(tmp_path, f"ok{n}.py", body)))
        for n, body in enumerate(steps)
    )
    failing = _script(tmp_path, "failing.py", "import json, sys\n" + output + "sys.exit(1)\n")
    # -u: stdout and stderr arrive in the order they were printed, as from the real tools.
    plan = JobPlan("demo", (*earlier, Step("download", (*PY, "-u", failing))))
    runner = _runner(tmp_path, {"demo": plan})
    job = _wait(runner, runner.submit("demo", {})[1]["id"])
    assert job["state"] == "failed"
    return str(job["error"])


# What a real download that hit a host off the allow-list printed: the cause first, then the
# Ollama hint as its last line (#79).
OLLAMA_HINT = (
    "print('[download] qwen3-14b: Ollama tag qwen3:14b; pull it with "
    "`uv run python tools/setup-ollama.py`', file=sys.stderr)\n"
)


def test_a_failed_download_event_is_the_error_not_the_last_line(tmp_path):
    output = (
        "print('[models] profile: cpu-16gb', file=sys.stderr)\n"
        "print(json.dumps({'model': 'm', 'file': 'f.gguf', 'phase': 'failed', 'bytes': 0,\n"
        "    'total': None, 'rate': None, 'eta': None,\n"
        "    'message': 'redirect to cdn.example.test is not on the allow-list'}), flush=True)\n"
        "print('[download] m: f.gguf: ERROR: something later', file=sys.stderr)\n" + OLLAMA_HINT
    )

    error = _failed_with(tmp_path, output)

    assert error == "download: m: f.gguf: redirect to cdn.example.test is not on the allow-list"


def test_without_an_event_the_first_failure_line_is_the_error(tmp_path):
    output = (
        "print('[license] m: Apache-2.0', file=sys.stderr)\n"
        "print('[download] m: request refused: cdn.example.test is not allowed', file=sys.stderr)\n"
        "print('[download] FAILED: m', file=sys.stderr)\n" + OLLAMA_HINT
    )

    error = _failed_with(tmp_path, output)

    assert error == "download: [download] m: request refused: cdn.example.test is not allowed"


@pytest.mark.parametrize(
    "line",
    [
        "[models] ERROR: cannot read tools/models.yaml",
        "[verify] m: MISSING (models/m.gguf)",
        "[verify] m: SHA256 MISMATCH in config.json",
        "[download] m: download failed after 5 attempts",
        "error: the profile is unknown",
    ],
)
def test_each_failure_word_marks_the_cause(tmp_path, line):
    output = "print('[models] profile: cpu-16gb')\n" + f"print({line!r})\n" + OLLAMA_HINT

    assert _failed_with(tmp_path, output) == f"download: {line}"


def test_without_a_failure_line_the_last_line_is_the_error(tmp_path):
    output = "print('first')\nprint('the last thing it said')\n"

    assert _failed_with(tmp_path, output) == "download: the last thing it said"


def test_an_earlier_steps_output_does_not_become_the_error(tmp_path):
    earlier = ("print('[setup] ERROR: harmless, and this step succeeded')\n",)

    error = _failed_with(tmp_path, "print('the real cause')\n", steps=earlier)

    assert error == "download: the real cause"


def test_a_silent_failure_names_the_exit_code(tmp_path):
    assert _failed_with(tmp_path, "") == "download failed (exit code 1)"


def test_the_error_is_capped_with_the_step_name(tmp_path):
    error = _failed_with(tmp_path, "print('ERROR: ' + 'x' * 5000)\n")

    assert len(error) == setup_jobs.ERROR_CAP
    assert error.startswith("download: ERROR: xxx")


def test_reads_as_failure():
    assert setup_jobs.reads_as_failure("[download] REFUSED: the license")
    assert setup_jobs.reads_as_failure("[model-pack] FAILED: m")
    assert not setup_jobs.reads_as_failure("[download] m: already present and verified")
    assert not setup_jobs.reads_as_failure(
        "[download] qwen3-14b: Ollama tag qwen3:14b; pull it with `setup-ollama.py`"
    )


def test_a_second_job_is_refused_while_one_runs_and_cancel_ends_it(tmp_path):
    started = tmp_path / "started"
    marker = tmp_path / "second-ran"
    first = _script(
        tmp_path,
        "first.py",
        f"import pathlib, time\npathlib.Path({str(started)!r}).write_text('x')\ntime.sleep(60)\n",
    )
    second = _script(
        tmp_path, "second.py", f"import pathlib\npathlib.Path({str(marker)!r}).write_text('x')\n"
    )
    plan = JobPlan("demo", (Step("download", (*PY, first)), Step("record", (*PY, second))))
    runner = _runner(tmp_path, {"demo": plan})
    job_id = runner.submit("demo", {})[1]["id"]
    _wait_for_file(started)

    assert runner.busy
    busy_status, busy_body = runner.submit("demo", {})
    assert busy_status == 409
    assert job_id in busy_body["error"]

    status, body = runner.cancel(job_id)

    assert status == 200
    assert body["state"] == "cancelled"
    assert body["ended_at"]
    assert not marker.exists(), "nothing after a cancel"
    assert not runner.busy
    assert runner.cancel(job_id)[0] == 409, "a finished job cannot be cancelled"


def test_an_invalid_job_is_a_bad_request_and_an_unknown_id_is_not_found(tmp_path):
    runner = _runner(tmp_path, {})

    assert runner.submit("nope", {}) == (400, {"error": "unknown job kind 'nope'"})
    assert runner.get("0123456789abcdef")[0] == 404
    assert runner.cancel("0123456789abcdef")[0] == 404


def test_a_closed_runner_takes_no_job_and_cancels_the_running_one(tmp_path):
    started = tmp_path / "started"
    first = _script(
        tmp_path,
        "first.py",
        f"import pathlib, time\npathlib.Path({str(started)!r}).write_text('x')\ntime.sleep(60)\n",
    )
    runner = _runner(tmp_path, {"demo": JobPlan("demo", (Step("download", (*PY, first)),))})
    job_id = runner.submit("demo", {})[1]["id"]
    _wait_for_file(started)

    runner.close(timeout_s=20)

    assert runner.get(job_id)[1]["state"] == "cancelled"
    assert runner.submit("demo", {})[0] == 409


def test_jobs_never_see_the_control_token(tmp_path, monkeypatch):
    monkeypatch.setenv("POLDER_CONTROL_TOKEN", "do-not-pass-this-on")
    monkeypatch.setenv("POLDER_CONTROL_URL", "http://127.0.0.1:1")
    script = _script(
        tmp_path,
        "env.py",
        "import json, os\nprint(json.dumps({'result': sorted(k for k in os.environ "
        "if k.startswith('POLDER_CONTROL'))}))\n",
    )
    runner = _runner(tmp_path, {"demo": JobPlan("demo", (Step("env", (*PY, script)),))})

    job = _wait(runner, runner.submit("demo", {})[1]["id"])

    assert job["result"] == []


# ---------------------------------------------------------------------------
# The restart hook (#224): after the last step, only when every step succeeded
# ---------------------------------------------------------------------------


def test_the_folder_job_names_the_config_whose_readers_restart(install, tmp_path):
    plan = setup_jobs.plan_job("filesystem-root", {"path": str(tmp_path)}, _ctx(install))

    assert plan.restart_services_for == "agents/filesystem/config.yaml"
    for kind in ("hardware", "find-packs"):
        assert setup_jobs.plan_job(kind, {}, _ctx(REPO_ROOT)).restart_services_for is None


class _Hook:
    """A restart hook that records what the job looked like when it was called."""

    def __init__(self, runner_box: list[JobRunner], fail: bool = False) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.box = runner_box
        self.fail = fail

    def __call__(self, config: str) -> list[str]:
        runner = self.box[0]
        job_id = next(iter(runner._jobs))
        self.calls.append((config, runner.get(job_id)[1]))
        if self.fail:
            raise TimeoutError("the restart did not end within 1 s")
        return ["filesystem-agent"]


def _hooked(tmp_path: Path, plan: JobPlan, fail: bool = False) -> tuple[JobRunner, _Hook]:
    box: list[JobRunner] = []
    hook = _Hook(box, fail=fail)
    box.append(_runner(tmp_path, {"demo": plan}, restart=hook))
    return box[0], hook


def _plan(*steps: Step) -> JobPlan:
    return JobPlan("demo", steps, restart_services_for="agents/filesystem/config.yaml")


def test_the_restart_hook_runs_after_the_last_step_and_its_names_join_the_result(tmp_path):
    seen = tmp_path / "seen"
    first = _script(tmp_path, "first.py", PROGRESS)
    second = _script(
        tmp_path,
        "second.py",
        f"import json, pathlib\npathlib.Path({str(seen)!r}).write_text('x')\n"
        "print(json.dumps({'result': {'config': 'c', 'root': '/docs'}}))\n",
    )
    runner, hook = _hooked(tmp_path, _plan(Step("one", (*PY, first)), Step("two", (*PY, second))))

    job = _wait(runner, runner.submit("demo", {})[1]["id"])

    assert job["state"] == "succeeded", job
    assert job["result"] == {"config": "c", "root": "/docs", "restarted": ["filesystem-agent"]}
    assert len(hook.calls) == 1
    config, during = hook.calls[0]
    assert config == "agents/filesystem/config.yaml"
    assert seen.exists(), "every step ran before the hook"
    assert during["state"] == "running", "the job still runs while the hook works"
    assert {k: during["progress"][k] for k in ("step", "step_index", "steps")} == {
        "step": "restart",
        "step_index": 3,
        "steps": 3,
    }


def test_a_failed_step_never_reaches_the_restart_hook(tmp_path):
    failing = _script(tmp_path, "failing.py", "import sys\nprint('ERROR: no')\nsys.exit(1)\n")
    runner, hook = _hooked(tmp_path, _plan(Step("root", (*PY, failing))))

    job = _wait(runner, runner.submit("demo", {})[1]["id"])

    assert (job["state"], job["error"]) == ("failed", "root: ERROR: no")
    assert hook.calls == []
    assert job["progress"]["steps"] == 2, "the restart step was announced, never reached"


def test_a_cancelled_job_never_reaches_the_restart_hook(tmp_path):
    started = tmp_path / "started"
    slow = _script(
        tmp_path,
        "slow.py",
        f"import pathlib, time\npathlib.Path({str(started)!r}).write_text('x')\ntime.sleep(60)\n",
    )
    runner, hook = _hooked(tmp_path, _plan(Step("root", (*PY, slow))))
    job_id = runner.submit("demo", {})[1]["id"]
    _wait_for_file(started)

    assert runner.cancel(job_id)[1]["state"] == "cancelled"
    assert hook.calls == []


def test_a_cancel_after_the_last_step_still_restarts(tmp_path):
    ok = _script(tmp_path, "ok.py", "import json\nprint(json.dumps({'result': {'root': '/d'}}))\n")
    runner, hook = _hooked(tmp_path, _plan(Step("root", (*PY, ok))))
    run_step = runner._run_step

    class LateCancel(threading.Event):
        """A cancel that arrives just after the runner counted the last step as done: the
        check right after the step still sees none, every later one does."""

        armed = False
        skipped = False

        def is_set(self) -> bool:
            if self.armed and not self.skipped:
                self.skipped = True
                return False
            return self.armed or super().is_set()

    def then_cancel(job: Any, index: int, step: Step) -> int:
        job.cancel = LateCancel()
        rc = run_step(job, index, step)
        job.cancel.armed = True
        return rc

    runner._run_step = then_cancel  # type: ignore[method-assign]

    job = _wait(runner, runner.submit("demo", {})[1]["id"])

    assert len(hook.calls) == 1, "the written config is applied"
    assert job["state"] == "succeeded"
    assert job["result"] == {"root": "/d", "restarted": ["filesystem-agent"]}


def test_a_failing_restart_hook_fails_the_job_with_restart_polder(tmp_path):
    ok = _script(tmp_path, "ok.py", "import json\nprint(json.dumps({'result': {'root': '/d'}}))\n")
    runner, hook = _hooked(tmp_path, _plan(Step("root", (*PY, ok))), fail=True)

    job = _wait(runner, runner.submit("demo", {})[1]["id"])

    assert len(hook.calls) == 1
    assert job["state"] == "failed"
    assert job["error"] == (
        "The folder is saved, but the documents agent did not restart: restart Polder."
    )
    assert (job["error_code"], job["error_params"]) == ("restart_failed", {})
    assert job["result"] is None
    assert job["progress"]["step"] == "restart"


def test_without_a_hook_the_job_ends_after_its_steps(tmp_path):
    ok = _script(tmp_path, "ok.py", "import json\nprint(json.dumps({'result': {'root': '/d'}}))\n")
    runner = _runner(tmp_path, {"demo": _plan(Step("root", (*PY, ok)))})

    job = _wait(runner, runner.submit("demo", {})[1]["id"])

    assert job["result"] == {"root": "/d"}, "no `restarted`: nothing was restarted"
    assert job["progress"]["steps"] == 1


# ---------------------------------------------------------------------------
# The reload hook: a model job in a running Polder (#422)
# ---------------------------------------------------------------------------


def _reloading(
    tmp_path: Path, plan: JobPlan, fail: bool = False
) -> tuple[JobRunner, list[dict[str, Any]]]:
    """A runner whose reload hook records the job as it is when the hook runs."""
    box: list[JobRunner] = []
    seen: list[dict[str, Any]] = []

    def hook() -> None:
        runner = box[0]
        seen.append(runner.get(next(iter(runner._jobs)))[1])
        if fail:
            raise RuntimeError("Polder is stopping")

    box.append(_runner(tmp_path, {"demo": plan}, reload=hook))
    return box[0], seen


def test_a_model_job_that_reloads_asks_for_it_before_it_counts_as_succeeded(tmp_path):
    ok = _script(tmp_path, "ok.py", "print('done')\n")
    plan = JobPlan(
        "demo", (Step("download", (*PY, ok)),), result={"profile": "p"}, reload_after=True
    )
    runner, seen = _reloading(tmp_path, plan)

    job = _wait(runner, runner.submit("demo", {})[1]["id"])

    assert job["state"] == "succeeded", job
    assert job["result"] == {"profile": "p"}
    assert len(seen) == 1
    assert seen[0]["state"] == "running", "whoever sees the job end sees the reload under way"


def test_a_failed_model_job_never_reloads(tmp_path):
    failing = _script(tmp_path, "failing.py", "import sys\nprint('ERROR: no')\nsys.exit(1)\n")
    plan = JobPlan("demo", (Step("download", (*PY, failing)),), reload_after=True)
    runner, seen = _reloading(tmp_path, plan)

    job = _wait(runner, runner.submit("demo", {})[1]["id"])

    assert job["state"] == "failed"
    assert seen == []


def test_a_plan_without_reload_after_never_reloads(tmp_path):
    ok = _script(tmp_path, "ok.py", "print('done')\n")
    runner, seen = _reloading(tmp_path, JobPlan("demo", (Step("download", (*PY, ok)),)))

    assert _wait(runner, runner.submit("demo", {})[1]["id"])["state"] == "succeeded"
    assert seen == []


def test_a_reload_that_cannot_start_fails_the_job_with_restart_polder(tmp_path):
    ok = _script(tmp_path, "ok.py", "print('done')\n")
    plan = JobPlan("demo", (Step("download", (*PY, ok)),), reload_after=True)
    runner, seen = _reloading(tmp_path, plan, fail=True)

    job = _wait(runner, runner.submit("demo", {})[1]["id"])

    assert len(seen) == 1
    assert (job["state"], job["error"]) == ("failed", setup_jobs.RELOAD_FAILED)


def test_running_kind_names_the_job_that_runs(tmp_path):
    started = tmp_path / "started"
    slow = _script(
        tmp_path,
        "slow.py",
        f"import pathlib, time\npathlib.Path({str(started)!r}).write_text('x')\ntime.sleep(60)\n",
    )
    runner = _runner(tmp_path, {"demo": JobPlan("demo", (Step("slow", (*PY, slow)),))})
    assert runner.running_kind() is None
    job_id = runner.submit("demo", {})[1]["id"]
    _wait_for_file(started)

    assert runner.running_kind() == "demo"
    runner.cancel(job_id)
    assert runner.running_kind() is None


# ---------------------------------------------------------------------------
# A failed or cancelled download records nothing
# ---------------------------------------------------------------------------

FAKE_DOWNLOAD = """\
import json, os, pathlib, sys, time
args = sys.argv[1:]
if args[0] != "download":
    sys.exit(0)
models = pathlib.Path(os.environ["POLDER_DATA_DIR"]) / "models"
models.mkdir(parents=True, exist_ok=True)
(models / "model.gguf.part").write_bytes(b"half")
print(json.dumps({"model": "m", "file": "model.gguf", "phase": "download", "bytes": 4,
                  "total": 8, "rate": 1, "eta": 4}), flush=True)
if os.environ.get("FAKE_DOWNLOAD") == "fail":
    print("[download] m: model.gguf: connection reset", file=sys.stderr)
    sys.exit(1)
time.sleep(60)
"""


@pytest.mark.parametrize("outcome", ["fail", "cancel"])
def test_a_failed_or_cancelled_download_records_nothing(install, tmp_path, monkeypatch, outcome):
    data = tmp_path / "data"
    monkeypatch.setenv("POLDER_DATA_DIR", str(data))
    monkeypatch.setenv("FAKE_DOWNLOAD", outcome)
    (install / "tools" / "download-models.py").write_text(FAKE_DOWNLOAD, encoding="utf-8")
    ctx = _ctx(install)
    runner = JobRunner(
        lambda kind, args: setup_jobs.plan_job(kind, args, ctx),
        cwd=install,
        new_group=False,
        log=lambda line: None,
    )

    status, body = runner.submit("download-models", {"profile": "cpu-16gb", "accept_licenses": []})
    assert status == 202
    part = data / "models" / "model.gguf.part"
    _wait_for_file(part)
    if outcome == "cancel":
        deadline = time.monotonic() + 30
        while not (runner.get(body["id"])[1]["progress"] or {}).get("phase"):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert runner.cancel(body["id"])[1]["state"] == "cancelled"
    job = _wait(runner, body["id"])

    assert job["state"] == ("failed" if outcome == "fail" else "cancelled")
    assert not (data / "state.json").exists(), "the profile is not recorded"
    assert not (data / "config").exists(), "no config is created"
    assert part.read_bytes() == b"half", "the .part file stays for the next attempt"
    status_now = setup_jobs.setup_status(
        install, {"POLDER_DATA_DIR": str(data)}, tools_dir=TOOLS_DIR
    )
    assert (status_now["state"], status_now["models"]) == ("models-missing", "missing")


def test_cancel_waits_five_seconds_then_answers_202_while_the_job_still_ends(tmp_path):
    import inspect

    assert inspect.signature(JobRunner.cancel).parameters["wait_s"].default == 5.0
    assert inspect.signature(JobRunner.close).parameters["timeout_s"].default == 15.0
    started = tmp_path / "started"
    script = _script(
        tmp_path,
        "slow.py",
        f"import pathlib, time\npathlib.Path({str(started)!r}).write_text('x')\ntime.sleep(60)\n",
    )
    runner = _runner(tmp_path, {"demo": JobPlan("demo", (Step("slow", (*PY, script)),))})
    job_id = runner.submit("demo", {})[1]["id"]
    _wait_for_file(started)
    runner._kill = lambda proc: None  # type: ignore[method-assign]

    status, body = runner.cancel(job_id, wait_s=0.2)

    assert (status, body["state"]) == (202, "running")
    del runner._kill
    assert runner.cancel(job_id)[1]["state"] == "cancelled"


def test_the_folder_step_reports_a_missing_folder_as_its_error(tmp_path, capsys):
    gone = str(tmp_path / "gone")
    assert setup_jobs.main(["filesystem-root", gone]) == 1

    event = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert "does not exist" in event["error"]
    # The code and the typed path, so the page can say it in its language (#261).
    assert event["code"] == "folder_missing"
    assert event["params"] == {"path": gone}


def test_folder_and_pack_refusals_carry_codes(tmp_path, monkeypatch):
    file = tmp_path / "notes.txt"
    file.write_text("x", encoding="utf-8")
    with pytest.raises(JobError) as caught:
        setup_jobs.check_folder(str(file))
    assert (caught.value.code, caught.value.params) == ("folder_not_a_folder", {"path": str(file)})
    with pytest.raises(JobError) as caught:
        setup_jobs.check_pack(str(tmp_path / "gone.zip"))
    assert caught.value.code == "pack_missing"
    with pytest.raises(JobError) as caught:
        setup_jobs.check_pack(str(file))
    assert caught.value.code == "pack_not_zip"

    monkeypatch.setattr(setup_jobs, "_resolved", lambda path: WEBDAV)
    with pytest.raises(JobError) as caught:
        setup_jobs.check_folder(str(tmp_path))
    assert caught.value.code == "folder_leads_to_webdav"
    assert caught.value.params == {"path": str(tmp_path), "target": WEBDAV}


def test_a_share_warning_carries_its_code_in_the_plan_and_in_the_step(
    install, tmp_path, monkeypatch
):
    share = "//fileserver.example.test/team/documents"  # absolute on every OS
    plan = setup_jobs.plan_job("filesystem-root", {"path": share}, _ctx(install))
    assert plan.warning_details == (
        {"code": "folder_on_share", "params": {"path": share}, "text": plan.warnings[0]},
    )

    monkeypatch.setattr(setup_jobs, "_resolved", lambda path: SHARE)
    (warning,) = setup_jobs.folder_warnings(str(tmp_path))
    assert warning.code == "folder_leads_to_share"
    assert dict(warning.params) == {"path": str(tmp_path), "target": SHARE}
    assert setup_jobs.check_folder(str(tmp_path)) == [warning.text]


def test_plan_warning_details_join_the_result(tmp_path):
    ok = _script(tmp_path, "ok.py", "import json\nprint(json.dumps({'result': {'root': '/d'}}))\n")
    detail = {"code": "folder_on_share", "params": {"path": "x"}, "text": "w"}
    plan = JobPlan("demo", (Step("root", (*PY, ok)),), warnings=("w",), warning_details=(detail,))
    runner = _runner(tmp_path, {"demo": plan})
    job = _wait(runner, runner.submit("demo", {})[1]["id"])
    assert job["result"] == {"root": "/d", "warnings": ["w"], "warning_details": [detail]}


def test_the_pack_check_step(tmp_path, capsys):
    assert setup_jobs.main(["check-pack", str(_zip(tmp_path / "models.zip"))]) == 0
    assert setup_jobs.main(["check-pack", str(tmp_path / "gone.zip")]) == 1
    assert "does not exist" in capsys.readouterr().out


def test_loading_setup_leaves_no_sdk_paths_module_behind(monkeypatch):
    """The installed SDK paths reach setup through its module, not through sys.modules (#262).

    A ``polder_sdk_paths_for_setup`` entry left in sys.modules breaks code that expects to be
    the one to lend or load it, such as the first start of a bundle in the launcher.
    """
    name = "polder_sdk_paths_for_setup"
    before = dict(sys.modules)
    monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setattr(setup_jobs, "_LOADED", {})
    try:
        setup = setup_jobs._load_tool(TOOLS_DIR, "setup.py", "polder_setup_for_jobs")

        assert name not in sys.modules
        assert setup.load_sdk_paths() is setup_jobs.paths
        assert name not in sys.modules
    finally:
        for added in set(sys.modules) - set(before):
            del sys.modules[added]


def _step_hardware_result(monkeypatch, tmp_path, report, capsys) -> dict[str, Any]:
    from polder_sdk import hardware

    monkeypatch.setenv("POLDER_PROFILES_DIR", str(REPO_ROOT / "profiles"))
    monkeypatch.setenv("POLDER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(hardware, "detect_hardware", lambda **_: report)
    assert setup_jobs._step_hardware(None) == 0
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])["result"]


def _mac(memory_gb: int):
    from polder_sdk.hardware import CpuInfo, GpuInfo, HardwareReport, MemoryInfo

    size = memory_gb * 1024**3
    return HardwareReport(
        os="macos",
        platform="Darwin",
        arch="arm64",
        cpu=CpuInfo(name="Apple M2 Max", neon=True),
        memory=MemoryInfo(visible_bytes=size, installed_bytes=size),
        gpus=[
            GpuInfo(
                source="system_profiler",
                name="Apple M2 Max",
                vendor="apple",
                shared_memory_bytes=size,
                unified_memory=True,
            )
        ],
    )


def test_the_hardware_step_adds_the_smaller_serving_profiles_marked_not_recommended(
    monkeypatch, tmp_path, capsys
):
    result = _step_hardware_result(monkeypatch, tmp_path, _mac(32), capsys)

    assert result["profile_id"] == "apple-silicon-32gb"
    by_id = {c["profile_id"]: c for c in result["candidates"]}
    assert list(by_id) == ["apple-silicon-32gb", "cpu-16gb", "apple-silicon-16gb"]
    assert by_id["apple-silicon-16gb"]["recommended"] is False
    assert "recommended" not in by_id["apple-silicon-32gb"]  # matches the contract's candidates
    assert "apple-silicon-36gb" not in by_id  # an ingest profile stays out of the wizard


def test_the_hardware_step_leaves_an_ingest_profile_with_a_memory_maximum_out(
    monkeypatch, tmp_path, capsys
):
    from polder_sdk import profile as profile_mod

    # Fits a 32 GB Mac like apple-silicon-16gb does; only its role keeps it out of the wizard.
    small_ingest = profile_mod.Profile(
        id="small-ingest",
        role="ingest",
        match={"os": "macos", "arch": "arm64", "memory_gb": {"min": 16, "max": 28}},
    )
    shipped = profile_mod.load_all_profiles()
    monkeypatch.setattr(profile_mod, "load_all_profiles", lambda: [*shipped, small_ingest])

    result = _step_hardware_result(monkeypatch, tmp_path, _mac(32), capsys)

    ids = [c["profile_id"] for c in result["candidates"]]
    assert "apple-silicon-16gb" in ids
    assert "small-ingest" not in ids


def test_the_hardware_step_adds_nothing_on_a_machine_the_smaller_profiles_do_not_fit(
    monkeypatch, tmp_path, capsys
):
    result = _step_hardware_result(monkeypatch, tmp_path, _mac(16), capsys)

    assert [c["profile_id"] for c in result["candidates"]] == ["apple-silicon-16gb", "cpu-16gb"]
    assert all("recommended" not in c for c in result["candidates"])


def test_a_non_recommended_serving_profile_is_accepted_by_the_download_job(install):
    ctx = _ctx(
        install,
        profiles=lambda: ["cpu-16gb", "apple-silicon-16gb"],
        role=lambda _profile: "serving",
    )

    plan = setup_jobs.plan_job(
        "download-models", {"profile": "apple-silicon-16gb", "accept_licenses": []}, ctx
    )

    assert plan.result == {"profile": "apple-silicon-16gb", "recorded": True}


def test_the_hardware_step_gives_every_choice_its_download_and_disk_space(
    monkeypatch, tmp_path, capsys
):
    """The sizes come from tools/models.yaml, so the wizard shows them before a download (#279)."""
    inventory = yaml.safe_load((REPO_ROOT / "tools" / "models.yaml").read_text(encoding="utf-8"))
    headroom = inventory["download_estimate"]["headroom_fraction"]

    def gguf_bytes(profile_id: str) -> int:
        return sum(
            entry["size"]
            for entry in inventory["models"]
            if entry.get("kind", "gguf") == "gguf"
            and (not entry.get("profiles") or profile_id in entry["profiles"])
        )

    result = _step_hardware_result(monkeypatch, tmp_path, _mac(64), capsys)

    downloads = result["downloads"]
    assert set(downloads) == set(setup_jobs.profile_ids(result))
    for profile_id, figures in downloads.items():
        assert figures["download_bytes"] == gguf_bytes(profile_id) > 0
        assert figures["disk_bytes"] == int(figures["download_bytes"] * (1 + headroom))
    largest, smallest = downloads["apple-silicon-64gb"], downloads["apple-silicon-16gb"]
    assert largest["download_bytes"] > smallest["download_bytes"]
    assert result["download_mbit_s"] == inventory["download_estimate"]["reference_mbit_s"]


def test_profile_downloads_is_empty_without_an_estimate_block(tmp_path):
    models_yaml = tmp_path / "models.yaml"
    models_yaml.write_text("models: []\n", encoding="utf-8")

    assert setup_jobs.profile_downloads(models_yaml, ["cpu-16gb"]) == {}


# ---------------------------------------------------------------------------
# Codes for the texts of a request run-all refuses and of a failed download (#261)
# ---------------------------------------------------------------------------


def _refusal(kind: str, args: dict[str, Any], install: Path) -> JobError:
    with pytest.raises(JobError) as refused:
        setup_jobs.plan_job(kind, args, _ctx(install))
    return refused.value


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ("\\\\.\\pipe\\models.zip", "path_device"),
        ("\\\\files.example.test@SSL@443\\dav\\models.zip", "path_webdav"),
        ("\\\\server\\share\\models.zip", "path_share"),
    ],
)
def test_a_refused_pack_location_has_a_code_and_says_what_it_is_for(install, path, code):
    error = _refusal("import-pack", {"profile": "cpu-16gb", "path": path}, install)
    assert (error.code, error.params) == (code, {"what": "pack"})


def test_a_refused_folder_location_says_it_is_for_a_folder(install):
    error = _refusal("filesystem-root", {"path": "\\\\.\\pipe\\x"}, install)
    assert (error.code, error.params) == ("path_device", {"what": "folder"})


def test_a_relative_path_has_a_code_with_the_path(install):
    error = _refusal("import-pack", {"profile": "cpu-16gb", "path": "models.zip"}, install)
    assert error.code == "path_not_absolute"
    assert error.params == {"what": "pack", "path": "models.zip"}


def test_a_pack_without_the_zip_name_has_a_code(install, tmp_path):
    other = str(tmp_path / "models.tar")
    error = _refusal("import-pack", {"profile": "cpu-16gb", "path": other}, install)
    assert (error.code, error.params) == ("pack_name_not_zip", {"path": other})


def test_a_folder_with_a_variable_has_a_code(install):
    error = _refusal("filesystem-root", {"path": "/data/${HOME}"}, install)
    assert (error.code, error.params) == ("folder_has_variable", {"path": "/data/${HOME}"})


def test_an_unknown_or_indexing_profile_has_a_code(install):
    unknown = _refusal("download-models", {"profile": "nope"}, install)
    assert (unknown.code, unknown.params) == ("profile_unknown", {"profile": "nope"})
    ingest = _refusal("download-models", {"profile": "ingest-box"}, install)
    assert (ingest.code, ingest.params) == ("profile_not_serving", {"profile": "ingest-box"})


def test_the_400_of_a_submitted_job_carries_the_code_and_the_values(install):
    runner = JobRunner(
        lambda kind, args: setup_jobs.plan_job(kind, args, _ctx(install)),
        cwd=install,
        new_group=False,
        log=lambda line: None,
    )

    status, body = runner.submit("import-pack", {"profile": "cpu-16gb", "path": "models.zip"})

    assert status == 400
    assert body["error"].startswith("`path` must be an absolute path")
    assert body["code"] == "path_not_absolute"
    assert body["params"] == {"what": "pack", "path": "models.zip"}


def test_the_400_of_a_refusal_without_a_code_has_no_code_fields(install):
    runner = JobRunner(
        lambda kind, args: setup_jobs.plan_job(kind, args, _ctx(install)),
        cwd=install,
        new_group=False,
        log=lambda line: None,
    )

    status, body = runner.submit("hardware", {"surprise": 1})

    assert status == 400
    assert set(body) == {"error"}


def test_a_failed_download_event_with_a_code_reaches_the_job(tmp_path):
    """download-models.py and model-pack.py name a failed file by a code (no ``error`` line)."""
    first = _script(
        tmp_path,
        "first.py",
        "import json, sys\n"
        "print(json.dumps({'phase': 'failed', 'model': 'm', 'file': 'f.gguf',\n"
        "    'message': 'HTTP 404 from example.test', 'code': 'download_http_error',\n"
        "    'params': {'host': 'example.test', 'status': 404}}), flush=True)\n"
        "sys.exit(1)\n",
    )
    runner = _runner(tmp_path, {"demo": JobPlan("demo", (Step("download", (*PY, first)),))})

    job = _wait(runner, runner.submit("demo", {})[1]["id"])

    assert job["state"] == "failed"
    assert job["error"] == "download: m: f.gguf: HTTP 404 from example.test"
    assert job["error_code"] == "download_http_error"
    assert job["error_params"] == {"host": "example.test", "status": 404}


def test_a_step_error_wins_over_an_earlier_failed_event_for_the_code(tmp_path):
    first = _script(
        tmp_path,
        "first.py",
        "import json, sys\n"
        "print(json.dumps({'phase': 'failed', 'model': 'm', 'file': 'f', 'message': 'a',\n"
        "    'code': 'download_http_error', 'params': {}}), flush=True)\n"
        "print(json.dumps({'error': 'b', 'code': 'download_no_space', 'params': {}}))\n"
        "sys.exit(1)\n",
    )
    runner = _runner(tmp_path, {"demo": JobPlan("demo", (Step("download", (*PY, first)),))})

    job = _wait(runner, runner.submit("demo", {})[1]["id"])

    assert job["error"] == "download: b"
    assert job["error_code"] == "download_no_space"


def test_a_failed_event_without_a_code_gives_the_job_none(tmp_path):
    first = _script(
        tmp_path,
        "first.py",
        "import json, sys\n"
        "print(json.dumps({'phase': 'failed', 'model': 'm', 'file': 'f', 'message': 'odd'}),\n"
        "    flush=True)\n"
        "sys.exit(1)\n",
    )
    runner = _runner(tmp_path, {"demo": JobPlan("demo", (Step("download", (*PY, first)),))})

    job = _wait(runner, runner.submit("demo", {})[1]["id"])

    assert job["error"] == "download: m: f: odd"
    assert "error_code" not in job


def test_a_failed_event_code_does_not_leak_into_the_next_step(tmp_path):
    first = _script(
        tmp_path,
        "first.py",
        "import json\nprint(json.dumps({'phase': 'failed', 'model': 'm', 'file': 'f',\n"
        "    'message': 'a', 'code': 'download_http_error', 'params': {}}), flush=True)\n",
    )
    second = _script(
        tmp_path, "second.py", "import sys\nprint('ERROR: the disk is full')\nsys.exit(1)\n"
    )
    runner = _runner(
        tmp_path,
        {"demo": JobPlan("demo", (Step("one", (*PY, first)), Step("two", (*PY, second))))},
    )

    job = _wait(runner, runner.submit("demo", {})[1]["id"])

    assert job["state"] == "failed"
    assert "error_code" not in job
