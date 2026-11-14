"""Unit tests for the media pruner (tools/prune-media.py).

This tool DELETES files, so the case that matters most is the one where it must not: a derived
thumbnail (`<media_id>.w256.webp`) belongs to a live image and is not an orphan. Its stem reads
as "<media_id>.w256", which matches no media id at all, so without the variant-aware split every
thumbnail of every still-referenced image would be removed on the next --apply.

Everything works on synthetic files and databases in pytest's tmp_path: no agent store, no real
data.
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

from agent_discovery import discover_agents, load_agent_config

# prune-media.py has a dash in its name (operator-tool convention), so it is loaded via
# importlib instead of a plain import.
_TOOL_PATH = Path(__file__).resolve().parents[1] / "prune-media.py"
_spec = importlib.util.spec_from_file_location("prune_media", _TOOL_PATH)
assert _spec is not None
assert _spec.loader is not None
prune_media = importlib.util.module_from_spec(_spec)
sys.modules["prune_media"] = prune_media
_spec.loader.exec_module(prune_media)


@pytest.fixture(autouse=True)
def _checkout_mode(monkeypatch):
    """A data directory would move every agent's database and media out of the test tree."""
    monkeypatch.delenv("POLDER_DATA_DIR", raising=False)


LIVE = "a" * 64
ORPHAN = "b" * 64


def _write(root: Path, name: str, size: int = 64) -> Path:
    path = root / name[:2] / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def _make_agent(root: Path, agent: str, *, referenced: list[str]) -> Path:
    """Create agents/<agent> with a manifest, a config, a database, and a media store."""
    agent_dir = root / "agents" / agent
    agent_dir.mkdir(parents=True)
    (agent_dir / "agent.yaml").write_text(f"id: {agent}\nversion: 0.0.1\n", encoding="utf-8")
    (agent_dir / "config.yaml").write_text(
        "storage:\n  database_path: data/test.db\nmedia:\n  dir: data/media\n", encoding="utf-8"
    )
    (agent_dir / "data").mkdir()
    conn = sqlite3.connect(agent_dir / "data" / "test.db")
    conn.execute("CREATE TABLE media (media_id TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE media_refs (media_id TEXT NOT NULL, ref_id TEXT)")
    for media_id in referenced:
        conn.execute("INSERT INTO media VALUES (?)", (media_id,))
        conn.execute("INSERT INTO media_refs VALUES (?, 'page-1')", (media_id,))
    conn.commit()
    conn.close()
    return agent_dir / "data" / "media"


def test_variants_of_a_live_image_are_kept(tmp_path: Path) -> None:
    root = tmp_path / "media"
    _write(root, f"{LIVE}.png")
    _write(root, f"{LIVE}.w256.webp")
    _write(root, f"{LIVE}.w512.webp")
    _write(root, f"{LIVE}.ocr.txt")

    result = prune_media.scan_store(root, {LIVE})

    assert result.orphans == []
    assert result.kept == 4


def test_variants_of_an_orphan_are_collected(tmp_path: Path) -> None:
    root = tmp_path / "media"
    _write(root, f"{ORPHAN}.png")
    _write(root, f"{ORPHAN}.w256.webp")
    _write(root, f"{ORPHAN}.ocr.txt")

    result = prune_media.scan_store(root, {LIVE})

    assert sorted(p.name for p in result.orphans) == [
        f"{ORPHAN}.ocr.txt",
        f"{ORPHAN}.png",
        f"{ORPHAN}.w256.webp",
    ]
    assert result.kept == 0


def test_live_and_orphan_are_separated_in_one_pass(tmp_path: Path) -> None:
    root = tmp_path / "media"
    _write(root, f"{LIVE}.png")
    _write(root, f"{LIVE}.w256.webp")
    _write(root, f"{ORPHAN}.png")
    _write(root, f"{ORPHAN}.w256.webp")

    result = prune_media.scan_store(root, {LIVE})

    assert {p.name for p in result.orphans} == {f"{ORPHAN}.png", f"{ORPHAN}.w256.webp"}
    assert result.kept == 2
    assert result.total == 4


def test_partial_writes_are_counted_but_never_touched(tmp_path: Path) -> None:
    """A running agent may be mid-write; .part files are reported, not removed."""
    root = tmp_path / "media"
    _write(root, f"{ORPHAN}.png.part")

    result = prune_media.scan_store(root, set())

    assert result.temp_files == 1
    assert result.orphans == []


def test_strip_variant_suffix_only_strips_a_real_variant() -> None:
    assert prune_media._strip_variant_suffix(f"{LIVE}.w256") == LIVE
    # A media id is hex, so ".w" followed by non-digits is part of the name rather than a
    # width, and must survive untouched.
    assert prune_media._strip_variant_suffix(f"{LIVE}.wide") == f"{LIVE}.wide"
    assert prune_media._strip_variant_suffix(LIVE) == LIVE


def test_agents_are_discovered_from_manifests(tmp_path: Path) -> None:
    _make_agent(tmp_path, "beta", referenced=[])
    _make_agent(tmp_path, "alpha", referenced=[])
    (tmp_path / "agents" / "not-an-agent").mkdir()  # no agent.yaml

    assert discover_agents(tmp_path) == ["alpha", "beta"]


def test_config_load_order_prefers_environment_then_local_then_example(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = tmp_path / "agents" / "demo"
    agent_dir.mkdir(parents=True)
    (agent_dir / "agent.yaml").write_text("id: demo\nconfig_env: POLDER_DEMO_CONFIG\n")
    (agent_dir / "config.example.yaml").write_text("storage:\n  database_path: example.db\n")
    monkeypatch.delenv("POLDER_DEMO_CONFIG", raising=False)
    monkeypatch.delenv("POLDER_PROFILE", raising=False)

    assert load_agent_config(tmp_path, "demo").path == agent_dir / "config.example.yaml"

    (agent_dir / "config.yaml").write_text("storage:\n  database_path: local.db\n")
    assert load_agent_config(tmp_path, "demo").path == agent_dir / "config.yaml"

    custom = tmp_path / "custom.yaml"
    custom.write_text("storage:\n  database_path: custom.db\n")
    monkeypatch.setenv("POLDER_DEMO_CONFIG", str(custom))
    config = load_agent_config(tmp_path, "demo")
    assert config.path == custom
    assert config.data["storage"]["database_path"] == "custom.db"


def test_dry_run_deletes_nothing_and_apply_removes_only_orphans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    media = _make_agent(tmp_path, "demo", referenced=[LIVE])
    kept = _write(media, f"{LIVE}.png")
    kept_variant = _write(media, f"{LIVE}.w256.webp")
    orphan = _write(media, f"{ORPHAN}.png")
    config = load_agent_config(tmp_path, "demo")

    ok, orphans, _ = prune_media.prune_agent("demo", config, apply=False, force=False)
    assert (ok, orphans) == (True, 1)
    assert orphan.exists()

    ok, removed, _ = prune_media.prune_agent("demo", config, apply=True, force=False)
    assert (ok, removed) == (True, 1)
    assert not orphan.exists()
    assert kept.exists()
    assert kept_variant.exists()


def test_apply_refuses_a_total_clean_out_without_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    media = _make_agent(tmp_path, "demo", referenced=[])
    orphan = _write(media, f"{ORPHAN}.png")
    config = load_agent_config(tmp_path, "demo")

    ok, removed, _ = prune_media.prune_agent("demo", config, apply=True, force=False)
    assert (ok, removed) == (False, 0)
    assert orphan.exists()

    ok, removed, _ = prune_media.prune_agent("demo", config, apply=True, force=True)
    assert (ok, removed) == (True, 1)
    assert not orphan.exists()
