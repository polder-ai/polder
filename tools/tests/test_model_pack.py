"""Tests for tools/model-pack.py: building a pack, and refusing or importing one offline.

Offline: no network is used (one test makes every connection fail); files and packs live in
tmp_path, and every malicious zip file is built here.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import socket
import stat
import sys
import warnings
import zipfile
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location("model_pack", TOOLS_DIR / "model-pack.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


mp = _load()
dm = mp.dm

REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
GGUF = b"GGUF pack payload"
TOKENIZER = b'{"tokenizer": true}'
CONFIG = b'{"config": true}'


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture(autouse=True)
def _checkout_mode(monkeypatch, tmp_path):
    """No data directory, no platform config of the developer's, no Hugging Face home."""
    for name in ("POLDER_DATA_DIR", "POLDER_CONFIG", "HF_HOME", "HF_HUB_CACHE", "POLDER_PROFILE"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setenv("POLDER_ROOT", str(tmp_path / "no-polder-root"))


def _inventory(
    tmp_path: Path, *, pinned: bool = True, restricted: bool = False, size: int | None = None
) -> Path:
    files = (
        f'\n    files:\n      - path: tokenizer.json\n        sha256: "{sha(TOKENIZER)}"\n'
        f'      - path: config.json\n        sha256: "{sha(CONFIG)}"'
    )
    license_lines = (
        'license: CC-BY-NC-4.0\n    license_warning: "Non-commercial use only."'
        if restricted
        else "license: MIT"
    )
    text = f"""\
models:
  - name: tiny
    kind: gguf
    repo_id: example/tiny-gguf
    filename: tiny.gguf
    revision: "{REVISION}"
    target_path: models/tiny.gguf
    sha256: "{sha(GGUF)}"
    size: {"null" if size is None else size}
    license: Apache-2.0
  - name: tok
    kind: hf
    repo_id: example/model
    revision: "{REVISION}"
    allow_patterns:
      - tokenizer.json
      - config.json
    cache_ref: main
    {license_lines}{files if pinned else ""}
  - name: chat
    kind: ollama
    repo_id: "qwen3:4b"
    license: Apache-2.0
"""
    config = tmp_path / "models.yaml"
    config.write_text(text, encoding="utf-8")
    return config


def _entries(config: Path, root: Path):
    return dm.load_entries(config, root)


def _source(tmp_path, monkeypatch, *, pinned=True):
    """A machine that downloaded the models: a GGUF and an hf snapshot in its cache."""
    root = tmp_path / "source"
    (root / "models").mkdir(parents=True)
    (root / "models" / "tiny.gguf").write_bytes(GGUF)
    monkeypatch.setenv("HF_HUB_CACHE", str(root / "hub"))
    entries = _entries(_inventory(tmp_path, pinned=pinned), root)
    tok = next(e for e in entries if e.name == "tok")
    for path, data in (("tokenizer.json", TOKENIZER), ("config.json", CONFIG)):
        part = dm.hf_part_path(tok, path)
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(data)
        dm.install_hf_file(tok, path, part, sha(data))
    dm.record_cache_ref(tok)
    return entries


def _make_pack(tmp_path, monkeypatch, *, pinned=True, name="pack.zip", **options) -> Path:
    entries = _source(tmp_path, monkeypatch, pinned=pinned)
    out = tmp_path / name
    assert mp.create_pack(entries, out, profile="cpu-16gb", **options) == 0
    return out


def _destination(tmp_path, monkeypatch, **inventory):
    """The air-gapped machine: an empty models folder and an empty cache."""
    root = tmp_path / "target"
    root.mkdir(exist_ok=True)
    monkeypatch.setenv("HF_HUB_CACHE", str(root / "hub"))
    return root, _entries(_inventory(tmp_path, **inventory), root)


def _nothing_written(root: Path) -> bool:
    return not (root / "models").exists() and not (root / "hub").exists()


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------


def test_create_lists_every_file_with_size_hash_and_the_pinned_entries(tmp_path, monkeypatch):
    pack = _make_pack(tmp_path, monkeypatch)

    with zipfile.ZipFile(pack) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        names = sorted(archive.namelist())
        infos = archive.infolist()
    assert names == sorted(
        [
            "manifest.json",
            "gguf/tiny/tiny.gguf",
            f"hf/example/model/{REVISION}/tokenizer.json",
            f"hf/example/model/{REVISION}/config.json",
        ]
    )
    assert all(info.compress_type == zipfile.ZIP_STORED for info in infos)
    assert manifest["format"] == "polder-model-pack"
    assert manifest["profile"] == "cpu-16gb"
    files = {record["path"]: record for record in manifest["files"]}
    assert files["tiny.gguf"]["sha256"] == sha(GGUF)
    assert files["tiny.gguf"]["size"] == len(GGUF)
    assert files["config.json"]["sha256"] == sha(CONFIG)
    models = {model["name"]: model for model in manifest["models"]}
    assert set(models) == {"tiny", "tok"}, "Ollama tags are not packed"
    assert models["tok"]["revision"] == REVISION
    assert models["tok"]["files"] == [
        {"path": "config.json", "sha256": sha(CONFIG)},
        {"path": "tokenizer.json", "sha256": sha(TOKENIZER)},
    ]
    assert str(tmp_path) not in json.dumps(manifest), "no local paths travel with a pack"


def test_two_packs_of_the_same_files_are_identical(tmp_path, monkeypatch):
    entries = _source(tmp_path, monkeypatch)
    first, second = tmp_path / "a.zip", tmp_path / "b.zip"
    assert mp.create_pack(entries, first, profile="") == 0
    assert mp.create_pack(entries, second, profile="") == 0
    assert first.read_bytes() == second.read_bytes()


def test_create_refuses_a_file_that_misses_its_pin(tmp_path, monkeypatch, capsys):
    entries = _source(tmp_path, monkeypatch)
    (tmp_path / "source" / "models" / "tiny.gguf").write_bytes(b"swapped")
    out = tmp_path / "pack.zip"

    assert mp.create_pack(entries, out, profile="") == 1
    assert "does not match its pin" in capsys.readouterr().err
    assert not out.exists()
    assert not out.with_name("pack.zip.part").exists()


def test_create_refuses_a_model_that_was_never_downloaded(tmp_path, monkeypatch, capsys):
    entries = _source(tmp_path, monkeypatch)
    (tmp_path / "source" / "models" / "tiny.gguf").unlink()

    assert mp.create_pack(entries, tmp_path / "pack.zip", profile="") == 1
    assert "download it first" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="links need a privilege on Windows")
def test_create_refuses_a_snapshot_link_that_leaves_the_cache(tmp_path, monkeypatch, capsys):
    entries = _source(tmp_path, monkeypatch)
    secret = tmp_path / "secret.txt"
    secret.write_text("not a model", encoding="utf-8")
    link = tmp_path / "source" / "hub" / "models--example--model" / "snapshots" / REVISION
    (link / "config.json").unlink()
    (link / "config.json").symlink_to(secret)

    assert mp.create_pack(entries, tmp_path / "pack.zip", profile="") == 1
    assert "outside its cache folder" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# import
# ---------------------------------------------------------------------------


def test_import_puts_every_file_where_a_download_would(tmp_path, monkeypatch):
    pack = _make_pack(tmp_path, monkeypatch)
    root, entries = _destination(tmp_path, monkeypatch)

    assert mp.import_pack(pack, entries) == 0

    assert (root / "models" / "tiny.gguf").read_bytes() == GGUF
    repo = root / "hub" / "models--example--model"
    assert (repo / "snapshots" / REVISION / "tokenizer.json").read_bytes() == TOKENIZER
    assert (repo / "snapshots" / REVISION / "config.json").read_bytes() == CONFIG
    assert (repo / "refs" / "main").read_text(encoding="utf-8") == REVISION
    tok = next(e for e in entries if e.name == "tok")
    assert dm.cmd_verify([e for e in entries if e.kind != "ollama"]) == 0
    assert dm.hf_snapshot_present(tok)
    assert not list((repo / "blobs").glob("*.part*"))


def test_import_never_opens_a_network_connection(tmp_path, monkeypatch):
    def no_network(*_args, **_kwargs):
        raise AssertionError("model-pack.py must not use the network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)

    pack = _make_pack(tmp_path, monkeypatch)
    _, entries = _destination(tmp_path, monkeypatch)
    assert mp.import_pack(pack, entries) == 0


def test_a_second_import_finds_the_files_present(tmp_path, monkeypatch, capsys):
    pack = _make_pack(tmp_path, monkeypatch)
    _, entries = _destination(tmp_path, monkeypatch)
    assert mp.import_pack(pack, entries) == 0
    capsys.readouterr()

    assert mp.import_pack(pack, entries) == 0
    assert capsys.readouterr().out.count("already present and verified") == 3


def test_unpinned_snapshot_files_need_allow_unpinned(tmp_path, monkeypatch, capsys):
    pack = _make_pack(tmp_path, monkeypatch, pinned=False, allow_unpinned=True)
    root, entries = _destination(tmp_path, monkeypatch, pinned=False)

    assert mp.import_pack(pack, entries) == 1
    assert "--allow-unpinned" in capsys.readouterr().err
    assert _nothing_written(root)

    assert mp.import_pack(pack, entries, allow_unpinned=True) == 0
    assert "pack's own hashes only" in capsys.readouterr().err


def test_a_restricted_license_must_be_accepted(tmp_path, monkeypatch, capsys):
    pack = _make_pack(tmp_path, monkeypatch)
    root, entries = _destination(tmp_path, monkeypatch, restricted=True)

    assert mp.import_pack(pack, entries) == 1
    assert "--accept-license" in capsys.readouterr().err
    assert _nothing_written(root)
    assert mp.import_pack(pack, entries, accepted=["tok"]) == 0


def test_a_member_whose_bytes_miss_the_pin_is_not_installed(tmp_path, monkeypatch, capsys):
    manifest, members = _contents(_make_pack(tmp_path, monkeypatch))
    members["gguf/tiny/tiny.gguf"] = b"GGUF pack paylOad"  # same size, other bytes
    tampered = _write_zip(tmp_path / "tampered.zip", manifest, members)
    root, entries = _destination(tmp_path, monkeypatch)

    assert mp.import_pack(tampered, entries) == 1

    assert "SHA256 MISMATCH" in capsys.readouterr().err
    assert not (root / "models" / "tiny.gguf").exists()
    assert not list((root / "models").glob("tiny.gguf.part*"))
    snapshot = root / "hub" / "models--example--model" / "snapshots" / REVISION
    assert (snapshot / "config.json").read_bytes() == CONFIG, "every file is atomic on its own"


# ---------------------------------------------------------------------------
# Ctrl-C: nothing unfinished stays behind, one line, exit code 130
# ---------------------------------------------------------------------------


def _ctrl_c_while_copying(monkeypatch) -> None:
    """The first copy writes a little, then the user presses Ctrl-C."""

    def interrupted(source, target, limit=None):
        target.write(source.read(4))
        raise KeyboardInterrupt

    monkeypatch.setattr(mp, "_copy_hashed", interrupted)


def test_ctrl_c_during_create_removes_the_unfinished_pack(tmp_path, monkeypatch):
    entries = _source(tmp_path, monkeypatch)
    out = tmp_path / "pack.zip"
    _ctrl_c_while_copying(monkeypatch)

    with pytest.raises(KeyboardInterrupt):
        mp.create_pack(entries, out, profile="")

    assert not out.exists()
    assert not out.with_name("pack.zip.part").exists()


def test_ctrl_c_during_import_leaves_no_part(tmp_path, monkeypatch):
    pack = _make_pack(tmp_path, monkeypatch)
    root, entries = _destination(tmp_path, monkeypatch)
    _ctrl_c_while_copying(monkeypatch)

    with pytest.raises(KeyboardInterrupt):
        mp.import_pack(pack, entries)

    assert not [p for p in root.rglob("*") if p.name.endswith((".part", ".part.json"))]


@pytest.mark.parametrize("progress", ["human", "json"])
def test_main_ctrl_c_exits_130(tmp_path, monkeypatch, capsys, progress):
    def interrupted(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(mp, "_run", interrupted)
    argv = ["import", str(tmp_path / "pack.zip"), "--progress", progress]

    try:
        rc = mp.main(argv)
    except KeyboardInterrupt:
        # An escaping KeyboardInterrupt would end the whole pytest session.
        pytest.fail("main() let KeyboardInterrupt escape (a traceback for the user)")

    assert rc == 130
    out, err = capsys.readouterr()
    assert out == ""
    lines = err.strip().splitlines()
    assert len(lines) == 1, err
    assert "interrupted" in lines[0]
    assert "again" in lines[0]


# ---------------------------------------------------------------------------
# Refused packs: nothing is written
# ---------------------------------------------------------------------------


def _contents(pack: Path) -> tuple[dict, dict[str, bytes]]:
    with zipfile.ZipFile(pack) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        members = {n: archive.read(n) for n in archive.namelist() if n != "manifest.json"}
    return manifest, members


def _write_zip(path: Path, manifest, members, extra=()) -> Path:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # zipfile warns about the duplicate-name case
        with zipfile.ZipFile(path, "w") as archive:
            for name, data in members.items():
                archive.writestr(name, data)
            for info, data in extra:
                archive.writestr(info, data)
            if manifest is not None:
                archive.writestr("manifest.json", json.dumps(manifest))
    return path


def _listed(manifest, member: str, data: bytes) -> None:
    manifest["files"].append(
        {
            "member": member,
            "model": "tiny",
            "kind": "gguf",
            "path": "tiny.gguf",
            "size": len(data),
            "sha256": sha(data),
        }
    )


def _traversal(manifest, members):
    members["../../evil.gguf"] = GGUF
    _listed(manifest, "../../evil.gguf", GGUF)
    return ()


def _absolute(manifest, members):
    members["/tmp/evil.gguf"] = GGUF
    _listed(manifest, "/tmp/evil.gguf", GGUF)
    return ()


def _backslash(manifest, members):
    members["gguf\\..\\..\\evil.gguf"] = GGUF
    return ()


def _drive(manifest, members):
    members["C:/evil.gguf"] = GGUF
    return ()


def _symlink(manifest, members):
    info = zipfile.ZipInfo("gguf/tiny/link")
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    _listed(manifest, "gguf/tiny/link", b"/etc/passwd")
    return ((info, b"/etc/passwd"),)


def _folder(manifest, members):
    return ((zipfile.ZipInfo("gguf/extra/"), b""),)


def _unknown(manifest, members):
    members["gguf/tiny/notes.txt"] = b"not in the manifest"
    return ()


def _unknown_model(manifest, members):
    manifest["files"][0]["model"] = "someone-elses-model"
    return ()


def _other_revision(manifest, members):
    for model in manifest["models"]:
        model["revision"] = "0" * 40
    return ()


def _other_hash(manifest, members):
    for record in manifest["files"]:
        if record["path"] == "tiny.gguf":
            members[record["member"]] = b"another model"
            record["sha256"] = sha(b"another model")
            record["size"] = len(b"another model")
    return ()


def _size_lie(manifest, members):
    manifest["files"][0]["size"] += 1
    return ()


def _incomplete(manifest, members):
    manifest["files"] = [r for r in manifest["files"] if r["path"] != "config.json"]
    members.pop(f"hf/example/model/{REVISION}/config.json")
    return ()


def _not_a_pack(manifest, members):
    manifest["format"] = "something-else"
    return ()


def _encrypted(manifest, members):
    """Marked encrypted in the central directory (zipfile cannot write such a member)."""
    return ENCRYPTED


ENCRYPTED = ("encrypted",)


def _mark_encrypted(path: Path, member: str) -> None:
    data = bytearray(path.read_bytes())
    at = data.find(b"PK\x01\x02")
    while at >= 0:
        length = int.from_bytes(data[at + 28 : at + 30], "little")
        if data[at + 46 : at + 46 + length] == member.encode():
            data[at + 8] |= 0x1
        at = data.find(b"PK\x01\x02", at + 4)
    path.write_bytes(bytes(data))


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (_traversal, "unsafe path"),
        (_absolute, "unsafe path"),
        (_backslash, "unsafe path"),
        (_drive, "unsafe path"),
        (_symlink, "symbolic link"),
        (_folder, "unsafe path"),
        (_unknown, "does not list"),
        (_unknown_model, "not a gguf entry"),
        (_other_revision, "tools/models.yaml pins"),
        (_other_hash, "tools/models.yaml pins"),
        (_size_lie, "size differs"),
        (_incomplete, "lacks config.json"),
        (_not_a_pack, "not a Polder model pack"),
        (_encrypted, "encrypted"),
    ],
)
def test_a_suspicious_pack_is_refused_before_anything_is_written(
    tmp_path, monkeypatch, capsys, mutate, reason
):
    manifest, members = _contents(_make_pack(tmp_path, monkeypatch))
    extra = mutate(manifest, members)
    pack = _write_zip(
        tmp_path / "suspicious.zip", manifest, members, () if extra is ENCRYPTED else extra
    )
    if extra is ENCRYPTED:
        _mark_encrypted(pack, "gguf/tiny/tiny.gguf")
    root, entries = _destination(tmp_path, monkeypatch)

    assert mp.import_pack(pack, entries) == 1

    assert reason in capsys.readouterr().err
    assert _nothing_written(root)
    assert not (tmp_path / "evil.gguf").exists()


def test_a_pack_without_a_manifest_or_with_duplicates_is_refused(tmp_path, monkeypatch, capsys):
    manifest, members = _contents(_make_pack(tmp_path, monkeypatch))
    root, entries = _destination(tmp_path, monkeypatch)

    bare = _write_zip(tmp_path / "bare.zip", None, members)
    assert mp.import_pack(bare, entries) == 1
    assert "no manifest.json" in capsys.readouterr().err

    name = next(iter(members))
    duplicate = _write_zip(tmp_path / "dup.zip", manifest, members, ((name, b"second copy"),))
    assert mp.import_pack(duplicate, entries) == 1
    assert "twice" in capsys.readouterr().err

    assert mp.import_pack(tmp_path / "missing.zip", entries) == 1
    (tmp_path / "junk.zip").write_bytes(b"not a zip file")
    assert mp.import_pack(tmp_path / "junk.zip", entries) == 1
    assert _nothing_written(root)


# ---------------------------------------------------------------------------
# The command line, through two data directories
# ---------------------------------------------------------------------------


def test_create_and_import_through_the_command_line(tmp_path, monkeypatch, capsys):
    config = _inventory(tmp_path)
    source = tmp_path / "Zoë" / "source-data"
    monkeypatch.setenv("POLDER_DATA_DIR", str(source))
    models = source / "models"
    models.mkdir(parents=True)
    (models / "tiny.gguf").write_bytes(GGUF)
    monkeypatch.setenv("HF_HOME", str(models / "huggingface"))
    tok = next(e for e in dm.load_entries(config) if e.name == "tok")
    for path, data in (("tokenizer.json", TOKENIZER), ("config.json", CONFIG)):
        part = dm.hf_part_path(tok, path)
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(data)
        dm.install_hf_file(tok, path, part, sha(data))
    pack = tmp_path / "Polder models.zip"

    create = ["create", "--config", str(config), "--out", str(pack), "--only", "tiny"]
    assert mp.main([*create, "--only", "tok"]) == 0

    target = tmp_path / "Zoë" / "target-data"
    monkeypatch.setenv("POLDER_DATA_DIR", str(target))
    monkeypatch.delenv("HF_HOME")
    capsys.readouterr()
    assert mp.main(["import", str(pack), "--config", str(config), "--progress", "json"]) == 0

    out = capsys.readouterr().out
    events = [json.loads(line) for line in io.StringIO(out)]
    assert {e["phase"] for e in events} == {"start", "done"}
    assert (target / "models" / "tiny.gguf").read_bytes() == GGUF
    snapshot = target / "models" / "huggingface" / "hub" / "models--example--model" / "snapshots"
    assert (snapshot / REVISION / "config.json").read_bytes() == CONFIG
    assert (target / "models" / ".polder-models").is_file()
    if sys.platform != "win32":
        assert stat.S_IMODE((target / "models").stat().st_mode) == 0o700
    assert os.environ["HF_HOME"] == str(target / "models" / "huggingface")


# ---------------------------------------------------------------------------
# Security review follow-ups
# ---------------------------------------------------------------------------


def test_create_refuses_an_unpinned_snapshot_without_the_flag(tmp_path, monkeypatch, capsys):
    entries = _source(tmp_path, monkeypatch, pinned=False)

    assert mp.create_pack(entries, tmp_path / "pack.zip", profile="") == 1
    assert "no `files:` hashes pinned" in capsys.readouterr().err
    assert not (tmp_path / "pack.zip").exists()


def test_a_compressed_member_is_refused(tmp_path, monkeypatch, capsys):
    """S1: create stores every file, so import accepts stored files only."""
    manifest, members = _contents(_make_pack(tmp_path, monkeypatch))
    pack = tmp_path / "deflated.zip"
    with zipfile.ZipFile(pack, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
        archive.writestr("manifest.json", json.dumps(manifest))
    root, entries = _destination(tmp_path, monkeypatch)

    assert mp.import_pack(pack, entries) == 1
    assert "compressed file in the pack" in capsys.readouterr().err
    assert _nothing_written(root)


def test_a_gguf_size_that_differs_from_the_inventory_is_refused(tmp_path, monkeypatch, capsys):
    """S1: models.yaml `size`, where set, must match the pack."""
    pack = _make_pack(tmp_path, monkeypatch)
    root, entries = _destination(tmp_path, monkeypatch, size=len(GGUF) + 1)

    assert mp.import_pack(pack, entries) == 1
    assert "tools/models.yaml says" in capsys.readouterr().err
    assert _nothing_written(root)

    root, entries = _destination(tmp_path, monkeypatch, size=len(GGUF))
    assert mp.import_pack(pack, entries) == 0


def test_a_pack_that_does_not_fit_on_the_disk_is_refused(tmp_path, monkeypatch, capsys):
    """S1: free space is checked against the files still to write, before writing any."""
    pack = _make_pack(tmp_path, monkeypatch)
    root, entries = _destination(tmp_path, monkeypatch)
    monkeypatch.setattr(mp.shutil, "disk_usage", lambda _path: shutil_usage(free=10))

    assert mp.import_pack(pack, entries) == 1
    assert "not enough free disk space" in capsys.readouterr().err
    assert _nothing_written(root)


def shutil_usage(*, free):
    import types

    return types.SimpleNamespace(total=10**12, used=10**12 - free, free=free)


def test_a_damaged_manifest_is_refused_not_raised(tmp_path, monkeypatch, capsys):
    """S2: a CRC error in manifest.json is a PackError."""
    manifest, members = _contents(_make_pack(tmp_path, monkeypatch))
    pack = _write_zip(tmp_path / "damaged.zip", manifest, members)
    data = pack.read_bytes()
    assert data.count(b'"polder-model-pack"') == 1
    pack.write_bytes(data.replace(b'"polder-model-pack"', b'"polder-model-pacK"'))
    root, entries = _destination(tmp_path, monkeypatch)

    assert mp.import_pack(pack, entries) == 1
    assert "manifest.json is damaged" in capsys.readouterr().err
    assert _nothing_written(root)


def test_a_deeply_nested_manifest_is_refused_not_raised(tmp_path, monkeypatch, capsys):
    """S2: json.loads raises RecursionError on deep nesting."""
    pack = tmp_path / "nested.zip"
    with zipfile.ZipFile(pack, "w") as archive:
        archive.writestr("manifest.json", "[" * 200_000 + "]" * 200_000)
    root, entries = _destination(tmp_path, monkeypatch)

    assert mp.import_pack(pack, entries) == 1
    assert "manifest.json is not valid JSON" in capsys.readouterr().err
    assert _nothing_written(root)


@pytest.mark.parametrize("name", ["gguf/tiny/NUL.gguf", "gguf/tiny/x.gguf.", "gguf/\u202etiny/x"])
def test_member_names_windows_or_people_would_misread_are_refused(
    tmp_path, monkeypatch, capsys, name
):
    """S4 applies to zip member names too."""
    manifest, members = _contents(_make_pack(tmp_path, monkeypatch))
    members[name] = b"x"
    pack = _write_zip(tmp_path / "names.zip", manifest, members)
    root, entries = _destination(tmp_path, monkeypatch)

    assert mp.import_pack(pack, entries) == 1
    assert "unsafe path" in capsys.readouterr().err
    assert _nothing_written(root)


# ---------------------------------------------------------------------------
# Codes for the setup wizard (#261): the JSON events name why an import failed
# ---------------------------------------------------------------------------


def _json_import(pack: Path, entries, **options) -> tuple[int, list[dict]]:
    """``(exit code, events)`` of an import that reports as JSON lines, as run-all runs it."""
    stream = io.StringIO()
    rc = mp.import_pack(pack, entries, progress=dm.Progress("json", stream), **options)
    return rc, [json.loads(line) for line in stream.getvalue().splitlines()]


def _error_line(events: list[dict]) -> dict:
    [line] = [event for event in events if "error" in event]
    assert set(line) == {"error", "code", "params"}
    return line


def test_a_file_that_misses_its_pin_is_a_failed_event_with_a_code(tmp_path, monkeypatch):
    manifest, members = _contents(_make_pack(tmp_path, monkeypatch))
    members["gguf/tiny/tiny.gguf"] = b"GGUF pack paylOad"  # same size, other bytes
    tampered = _write_zip(tmp_path / "tampered.zip", manifest, members)
    _root, entries = _destination(tmp_path, monkeypatch)

    rc, events = _json_import(tampered, entries)

    assert rc == 1
    [failed] = [event for event in events if event["phase"] == "failed"]
    assert "SHA256 MISMATCH" in failed["message"]
    assert failed["code"] == "pack_checksum_mismatch"
    assert failed["params"] == {"expected": sha(GGUF), "actual": sha(b"GGUF pack paylOad")}


@pytest.mark.parametrize(
    ("make", "code"),
    [
        (
            lambda tmp, manifest, members: _write_zip(tmp / "a.zip", None, members),
            "pack_not_a_pack",
        ),
        (
            lambda tmp, manifest, members: _write_zip(
                tmp / "b.zip", {**manifest, "format": "other"}, members
            ),
            "pack_not_a_pack",
        ),
        (
            lambda tmp, manifest, members: _write_zip(
                tmp / "c.zip", {**manifest, "version": 99}, members
            ),
            "pack_version_unsupported",
        ),
        (
            lambda tmp, manifest, members: _write_zip(
                tmp / "d.zip", manifest, members, ((next(iter(members)), b"second copy"),)
            ),
            "pack_damaged",
        ),
    ],
    ids=["no-manifest", "other-format", "other-version", "duplicate-member"],
)
def test_a_refused_pack_says_why_as_a_code(tmp_path, monkeypatch, make, code):
    manifest, members = _contents(_make_pack(tmp_path, monkeypatch))
    pack = make(tmp_path, manifest, members)
    root, entries = _destination(tmp_path, monkeypatch)

    rc, events = _json_import(pack, entries)

    assert rc == 1
    line = _error_line(events)
    assert line["code"] == code
    assert line["error"]
    if code == "pack_version_unsupported":
        assert line["params"] == {"version": "99"}
    if code == "pack_damaged":
        assert "twice" in line["params"]["detail"]
    assert _nothing_written(root)


def test_a_pack_that_cannot_be_opened_names_the_file(tmp_path, monkeypatch):
    _root, entries = _destination(tmp_path, monkeypatch)
    junk = tmp_path / "junk.zip"
    junk.write_bytes(b"not a zip file")

    rc, events = _json_import(junk, entries)

    assert rc == 1
    line = _error_line(events)
    assert line["code"] == "pack_cannot_open"
    assert line["params"]["path"] == str(junk)
    assert line["params"]["reason"]


def test_a_license_the_pack_needs_accepted_is_a_refused_pack(tmp_path, monkeypatch):
    pack = _make_pack(tmp_path, monkeypatch)
    _root, entries = _destination(tmp_path, monkeypatch, restricted=True)

    rc, events = _json_import(pack, entries)

    assert rc == 1
    line = _error_line(events)
    assert line["code"] == "pack_refused"
    assert "--accept-license" in line["params"]["detail"]


def test_a_pack_that_does_not_fit_the_disk_says_so_as_a_code(tmp_path, monkeypatch):
    pack = _make_pack(tmp_path, monkeypatch)
    _root, entries = _destination(tmp_path, monkeypatch)
    monkeypatch.setattr(mp, "space_problems", lambda plan: ["/x: the pack needs 9.00 GB"])

    rc, events = _json_import(pack, entries)

    assert rc == 1
    line = _error_line(events)
    assert line["code"] == "pack_no_space"
    assert line["params"] == {"detail": "/x: the pack needs 9.00 GB"}


def test_human_mode_prints_no_json_for_a_refused_pack(tmp_path, monkeypatch, capsys):
    _root, entries = _destination(tmp_path, monkeypatch)
    (tmp_path / "junk.zip").write_bytes(b"not a zip file")

    assert mp.import_pack(tmp_path / "junk.zip", entries) == 1

    out, err = capsys.readouterr()
    assert out == ""
    assert "cannot open" in err
