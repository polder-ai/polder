"""run-all verifies a GGUF model against its pin before llama-server starts (#311)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import model_pin  # noqa: E402

CONTENT = b"synthetic gguf bytes"
PIN = hashlib.sha256(CONTENT).hexdigest()


@pytest.fixture
def model(tmp_path: Path) -> Path:
    path = tmp_path / "m.gguf"
    path.write_bytes(CONTENT)
    return path


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError:
        if sys.platform != "win32":
            raise
        # Windows without the right to create symlinks.
        pytest.skip("this machine cannot create symlinks")


def test_a_matching_model_is_hashed_once_then_trusted_by_its_stamp(model, monkeypatch):
    assert model_pin.verify_model(model, PIN.upper()) == "hashed"
    assert json.loads(model_pin.stamp_path(model).read_text())["sha256"] == PIN
    monkeypatch.setattr(model_pin, "sha256_of", lambda _p: pytest.fail("hashed again"))
    assert model_pin.verify_model(model, PIN) == "stamp"


def test_a_model_that_does_not_match_is_refused_and_leaves_no_stamp(model):
    with pytest.raises(model_pin.ModelPinError, match="does not match its pinned SHA-256"):
        model_pin.verify_model(model, "0" * 64)
    assert not model_pin.stamp_path(model).exists()


def test_a_replaced_file_is_hashed_again_and_refused(model):
    model_pin.verify_model(model, PIN)
    model.write_bytes(b"tampered bytes, same stamp")
    with pytest.raises(model_pin.ModelPinError):
        model_pin.verify_model(model, PIN)
    assert not model_pin.stamp_path(model).exists()


def test_a_changed_modification_time_or_pin_needs_a_new_hash(model, monkeypatch):
    model_pin.verify_model(model, PIN)
    st = model.stat()
    os.utime(model, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert model_pin.verify_model(model, PIN) == "hashed"
    with pytest.raises(model_pin.ModelPinError):
        model_pin.verify_model(model, "f" * 64)


def test_an_unreadable_stamp_means_a_full_hash(model):
    model_pin.stamp_path(model).write_text("{not json")
    assert model_pin.verify_model(model, PIN) == "hashed"


def test_find_pin_matches_the_file_not_the_spelling(tmp_path):
    (tmp_path / "models").mkdir()
    b = tmp_path / "models" / "b.gguf"
    b.write_bytes(b"x")
    inventory = {
        "models": [
            {"name": "a", "kind": "hf", "target_path": "models/a.gguf", "sha256": "1" * 64},
            {"name": "b", "kind": "gguf", "target_path": "models/b.gguf", "sha256": "AB" * 32},
            {"name": "c", "kind": "gguf", "target_path": "models/c.gguf", "sha256": None},
        ]
    }

    def to_path(target: str) -> Path:
        return tmp_path / target

    assert model_pin.find_pin(inventory, b, to_path) == (True, "ab" * 32)
    # Another spelling of the same file still finds the pin.
    assert model_pin.find_pin(inventory, tmp_path / "models" / ".." / "models" / "b.gguf", to_path)[
        0
    ]
    # An entry without a pin is found, with no pin; an unknown file and a non-GGUF entry are not.
    assert model_pin.find_pin(inventory, tmp_path / "models" / "c.gguf", to_path) == (True, None)
    assert model_pin.find_pin(inventory, tmp_path / "models" / "a.gguf", to_path) == (False, None)
    assert model_pin.find_pin(inventory, tmp_path / "own.gguf", to_path) == (False, None)
    for broken in (None, {}, {"models": 5}, "text"):
        with pytest.raises(model_pin.ModelPinError, match="no `models:` list"):
            model_pin.find_pin(broken, b, to_path)
    # A link to the file finds the pin too. Last: a machine without symlinks skips from here.
    link = tmp_path / "link.gguf"
    _symlink_or_skip(link, b)
    assert model_pin.find_pin(inventory, link, to_path) == (True, "ab" * 32)


def test_a_same_size_edit_with_the_old_mtime_is_caught_by_the_change_time(model):
    if os.name == "nt":
        pytest.skip("Windows has no change time")
    model_pin.verify_model(model, PIN)
    st = model.stat()
    # Linux before 6.13 stamps files from a coarse clock, so a write right after the stamp can keep
    # the same change time. Write again until the change time moves, as a later edit would.
    for _ in range(200):
        model.write_bytes(b"x" * len(CONTENT))  # same size, new content
        if model.stat().st_ctime_ns != st.st_ctime_ns:
            break
        time.sleep(0.005)
    os.utime(model, ns=(st.st_atime_ns, st.st_mtime_ns))  # old modification time back
    with pytest.raises(model_pin.ModelPinError):
        model_pin.verify_model(model, PIN)


def test_a_stamp_that_is_not_a_plain_file_is_not_trusted(model, tmp_path):
    real = tmp_path / "real.json"
    model_pin.verify_model(model, PIN)
    real.write_text(model_pin.stamp_path(model).read_text())
    model_pin.stamp_path(model).unlink()
    _symlink_or_skip(model_pin.stamp_path(model), real)
    assert model_pin.verify_model(model, PIN) == "hashed"  # hashed again, then rewritten
    assert not model_pin.stamp_path(model).is_symlink()


def test_an_unreadable_model_is_a_pin_error_not_a_crash(model):
    model.chmod(0)
    if os.access(model, os.R_OK):
        model.chmod(0o600)
        pytest.skip("running with permissions that ignore file modes")
    try:
        with pytest.raises(model_pin.ModelPinError, match="cannot be read"):
            model_pin.verify_model(model, PIN)
    finally:
        model.chmod(0o600)


def test_a_mismatch_in_a_read_only_folder_still_reports_the_mismatch(model, monkeypatch):
    model_pin.verify_model(model, PIN)

    def deny(self, missing_ok=False):
        raise PermissionError("read-only")

    monkeypatch.setattr(Path, "unlink", deny)
    with pytest.raises(model_pin.ModelPinError, match="does not match"):
        model_pin.verify_model(model, "0" * 64)


def test_a_folder_that_cannot_be_written_means_a_hash_at_every_start(model, monkeypatch):
    def deny(*_a, **_k):
        raise PermissionError("read-only")

    monkeypatch.setattr(model_pin.tempfile, "mkstemp", deny)
    assert model_pin.verify_model(model, PIN) == "hashed-unstamped"
    assert not model_pin.stamp_path(model).exists()


def test_a_file_that_changes_while_it_is_hashed_is_not_stamped(model, monkeypatch):
    real = model_pin._identity
    calls = {"n": 0}

    def shifting(st, pin):
        calls["n"] += 1
        ident = real(st, pin)
        if calls["n"] == 2:  # the identity read after hashing differs from the one before
            ident["mtime_ns"] = int(ident["mtime_ns"]) + 1
        return ident

    monkeypatch.setattr(model_pin, "_identity", shifting)
    with pytest.raises(model_pin.ModelPinError, match="changed while"):
        model_pin.verify_model(model, PIN)
    assert not model_pin.stamp_path(model).exists()


def _load_run_all():
    # Reuse the module another test file loaded, so all tests share one module state.
    if "run_all" in sys.modules:
        return sys.modules["run_all"]
    spec = importlib.util.spec_from_file_location("run_all", TOOLS_DIR / "run-all.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


def _run_all_with_model(tmp_path, monkeypatch, sha256_line):
    run_all = _load_run_all()
    models = tmp_path / "models"
    models.mkdir(exist_ok=True)
    (models / "m.gguf").write_bytes(CONTENT)
    inventory = tmp_path / "models.yaml"
    inventory.write_text(
        f"models:\n  - name: m\n    kind: gguf\n    target_path: models/m.gguf\n{sha256_line}",
        encoding="utf-8",
    )
    monkeypatch.setattr(run_all, "MODELS_INVENTORY", inventory)
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(run_all, "find_llama_server", lambda: Path("/usr/bin/llama-server"))
    spec = {"type": "llama-server", "port": 8005, "model": "models/m.gguf"}
    return run_all, models, inventory, spec


def test_run_all_refuses_to_resolve_a_llama_server_whose_model_does_not_match(
    tmp_path, monkeypatch
):
    run_all, models, inventory, spec = _run_all_with_model(
        tmp_path, monkeypatch, f'    sha256: "{"0" * 64}"\n'
    )
    with pytest.raises(ValueError, match=r"inference: m\.gguf does not match"):
        run_all.resolve_command("inference", spec)

    inventory.write_text(inventory.read_text().replace("0" * 64, PIN), encoding="utf-8")
    resolved = run_all.resolve_command("inference", spec)
    assert str(models / "m.gguf") in resolved.cmd


def test_run_all_refuses_an_entry_without_a_pin_and_an_unreadable_inventory(tmp_path, monkeypatch):
    run_all, _models, inventory, spec = _run_all_with_model(
        tmp_path, monkeypatch, "    sha256: null\n"
    )
    with pytest.raises(ValueError, match="has no sha256 pin"):
        run_all.resolve_command("inference", spec)
    inventory.write_text("models: [unclosed", encoding="utf-8")
    with pytest.raises(ValueError, match=r"cannot read models\.yaml"):
        run_all.resolve_command("inference", spec)
    inventory.unlink()
    with pytest.raises(ValueError, match=r"cannot read models\.yaml"):
        run_all.resolve_command("inference", spec)


def test_run_all_starts_a_model_no_entry_covers_with_a_warning(tmp_path, monkeypatch):
    run_all, models, _inventory, spec = _run_all_with_model(tmp_path, monkeypatch, "")
    (models / "own.gguf").write_bytes(b"own")
    monkeypatch.setattr(run_all, "_LLAMA_WARNED", set())
    warnings: list[str] = []
    monkeypatch.setattr(run_all, "warn", warnings.append)
    resolved = run_all.resolve_command("inference", {**spec, "model": "models/own.gguf"})
    assert str(models / "own.gguf") in resolved.cmd
    assert any("is not in tools/models.yaml" in w for w in warnings)


class _Child:
    """A Popen stand-in that stays running with no output."""

    def __init__(self, cmd, **_kwargs):
        self.cmd = cmd
        self.stdout = iter(())
        self.pid = 4242

    def poll(self):
        return None


def test_every_restart_of_llama_server_checks_the_pin_again(tmp_path, monkeypatch, capsys):
    run_all, models, _inventory, spec = _run_all_with_model(
        tmp_path, monkeypatch, f'    sha256: "{PIN}"\n'
    )
    started: list[_Child] = []
    monkeypatch.setattr(
        run_all.subprocess,
        "Popen",
        lambda cmd, **kw: started.append(_Child(cmd, **kw)) or started[-1],
    )
    checks: list[str] = []
    real = run_all.verify_model_pin

    def counting(name, model, path, inventory=None):
        checks.append(name)
        return real(name, model, path, inventory)

    monkeypatch.setattr(run_all, "verify_model_pin", counting)
    resolved = run_all.resolve_command("inference", spec)
    service = run_all.Service("inference", resolved)
    assert checks == ["inference"], "resolving checks the pin once"

    assert service.start()
    assert checks == ["inference"], "the first start does not hash the model a second time"

    # A restart after a crash: the cached command is reused, the model is checked again.
    assert service.start()
    assert checks == ["inference", "inference"]
    assert len(started) == 2

    # The model was replaced while llama-server ran: the restart is refused.
    (models / "m.gguf").write_bytes(b"tampered bytes")
    capsys.readouterr()
    assert not service.start()
    assert len(started) == 2, "no llama-server was started on the changed model"
    assert service.proc is None
    err = capsys.readouterr().err
    assert "inference: m.gguf does not match its pinned SHA-256" in err
    assert "inference is not restarted" in err

    # The file is the pinned one again: the next restart goes through.
    (models / "m.gguf").write_bytes(CONTENT)
    assert service.start()
    assert len(started) == 3


def _crashed_service(tmp_path, monkeypatch):
    """A llama-server service that started once, with its model pinned, then crashed."""
    run_all, models, _inventory, spec = _run_all_with_model(
        tmp_path, monkeypatch, f'    sha256: "{PIN}"\n'
    )
    started: list[_Child] = []
    monkeypatch.setattr(
        run_all.subprocess,
        "Popen",
        lambda cmd, **kw: started.append(_Child(cmd, **kw)) or started[-1],
    )
    now = [0.0]
    policy = run_all.parse_restart_policy("inference", {"restart": "on-failure"})
    service = run_all.Service(
        "inference", run_all.resolve_command("inference", spec), policy, clock=lambda: now[0]
    )
    assert service.start()
    service.proc = None  # the child crashed
    run_all._on_exit(service, 1, lambda: now[0])
    assert service.restart_pending
    return run_all, models, service, started, now


def test_a_restart_refused_for_a_mismatch_stays_down_without_backoff(tmp_path, monkeypatch):
    run_all, models, service, started, now = _crashed_service(tmp_path, monkeypatch)
    service.last_error = "ERROR: the crash line of the first start"
    (models / "m.gguf").write_bytes(b"tampered bytes")
    hashed: list[Path] = []
    real_hash = run_all.model_pin.verify_model
    monkeypatch.setattr(
        run_all.model_pin,
        "verify_model",
        lambda path, pin: hashed.append(path) or real_hash(path, pin),
    )

    now[0] = 3600.0
    run_all.supervise_tick([service], lambda: False, clock=lambda: now[0])

    assert len(started) == 1, "the restart did not start llama-server"
    assert service.gave_up, "a mismatch does not heal by waiting"
    assert not service.restart_pending, "no backoff is scheduled for it"
    last_error, previous = service.last_error_report()
    assert "inference: m.gguf does not match its pinned SHA-256" in last_error
    assert not previous, "/status shows the refusal, not the crash line of the first start"

    # Later ticks neither hash the multi-GB model again nor start anything.
    now[0] = 7200.0
    run_all.supervise_tick([service], lambda: False, clock=lambda: now[0])
    assert len(hashed) == 1
    assert len(started) == 1


def test_a_restart_refused_for_an_unreadable_model_goes_through_the_crash_backoff(
    tmp_path, monkeypatch
):
    run_all, models, service, started, now = _crashed_service(tmp_path, monkeypatch)
    (models / "m.gguf").unlink()  # a share that is not mounted yet may come back

    now[0] = 3600.0
    run_all.supervise_tick([service], lambda: False, clock=lambda: now[0])

    assert len(started) == 1
    assert not service.gave_up
    assert service.restart_pending, "the refusal is a failed start: the next backoff is scheduled"
    assert "cannot be read for verification" in service.last_error_report()[0]


def test_a_service_run_all_refuses_to_plan_carries_the_prefix_polder_start_reads(
    tmp_path, monkeypatch
):
    from polder_launcher import cli

    run_all, models, _inventory, spec = _run_all_with_model(
        tmp_path, monkeypatch, f'    sha256: "{PIN}"\n'
    )
    (models / "m.gguf").unlink()

    planned = run_all.plan_services([("inference", spec)], detached=False)

    assert planned.runners == []
    assert planned.skip_reasons["inference"].startswith(cli.CONFIG_PROBLEM_PREFIX)
    assert run_all.CONFIG_PROBLEM_PREFIX == cli.CONFIG_PROBLEM_PREFIX
