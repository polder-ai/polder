#!/usr/bin/env python3
"""Find (and with ``--apply`` remove) model and runtime files Polder no longer uses.

After a model or llama.cpp upgrade is verified, the old files linger. This
operator tool reports them, and deletes them only with ``--apply`` (asking per
item unless ``-y`` is given)::

    uv run python tools/cleanup-models.py            # dry run: report only
    uv run python tools/cleanup-models.py --apply    # delete, with confirmation
    uv run python tools/cleanup-models.py --apply -y # delete without confirmation

What it looks at:

1. The models directory (``models/`` in a checkout; ``<data>/models`` with
   ``POLDER_DATA_DIR`` set; ``paths.modelsDir`` from ``polder.yaml`` when set):
   GGUF files that no ``target_path`` in ``tools/models.yaml`` references.
   Only regular files count: a folder or link named ``*.gguf`` is skipped with a
   note. The tool refuses a models folder that is your home folder or a
   filesystem root, and in a relocated models folder (``<data>/models`` or
   ``paths.modelsDir``) ``--apply -y`` needs the ``.polder-models`` marker that
   ``tools/download-models.py`` leaves there; without it, confirm each file.
2. The llama.cpp install directory (``install_dir`` in ``tools/llama.yaml``):
   installs other than the active one recorded in ``active.json``.
3. The Hugging Face cache: only the repositories listed under
   ``superseded.hf`` in ``tools/models.yaml``. The cache can be shared with
   other projects, so nothing else in it is ever touched.
4. Ollama: prints ``ollama rm`` suggestions for ``superseded.ollama`` tags;
   it never runs them.

Never touched: ``data/``, ``exports/``, and virtual environments.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
MODELS_DIR = REPO_ROOT / "models"
MODELS_YAML = REPO_ROOT / "tools" / "models.yaml"
LLAMA_YAML = REPO_ROOT / "tools" / "llama.yaml"


def _load_yaml(path: Path) -> dict[str, Any]:
    try:
        import yaml
    except ImportError:
        print(
            "PyYAML is missing. Run `uv sync --all-packages`, then "
            "`uv run python tools/cleanup-models.py`.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


def relocated_models_dir() -> Path | None:
    """``paths.modelsDir``, else ``<data>/models``; None for the checkout's ``models/``."""
    from polder_sdk.platform_config import configured_models_dir

    return configured_models_dir()


def hf_cache_dir() -> Path:
    """The Hugging Face hub cache, resolved like huggingface_hub does."""
    if os.environ.get("HF_HUB_CACHE"):
        return Path(os.environ["HF_HUB_CACHE"])
    if os.environ.get("HF_HOME"):
        return Path(os.environ["HF_HOME"]) / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def dir_size(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file() and not item.is_symlink():
                total += item.stat().st_size
        except OSError:
            continue
    return total


def fmt_gb(nbytes: int) -> str:
    return f"{nbytes / 1e9:6.2f} GB"


def referenced_targets(models: dict[str, Any], relocated: Path | None = None) -> set[Path]:
    """Every ``target_path``, resolved as download-models.py resolves it (``model_path``)."""
    from polder_sdk.paths import model_path

    targets: set[Path] = set()
    for entry in models.get("models") or []:
        raw = str((entry or {}).get("target_path") or "").strip()
        if raw:
            path = Path(raw).expanduser()
            if not path.is_absolute():
                path = model_path(str(path), root=REPO_ROOT, models=relocated)
            targets.add(path.resolve())
    return targets


def is_regular_file(path: Path) -> bool:
    """A regular file itself: not a folder, and not a link (``lstat``)."""
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def orphan_ggufs(models: dict[str, Any], relocated: Path | None = None) -> list[Path]:
    """Regular GGUF files in the models directory that no ``target_path`` names."""
    models_dir = relocated if relocated is not None else MODELS_DIR
    if not models_dir.is_dir():
        return []
    referenced = referenced_targets(models, relocated)
    return sorted(
        p for p in models_dir.glob("*.gguf") if is_regular_file(p) and p.resolve() not in referenced
    )


def irregular_ggufs(models_dir: Path) -> list[Path]:
    """Entries named ``*.gguf`` that are not regular files; reported, never deleted."""
    if not models_dir.is_dir():
        return []
    return sorted(p for p in models_dir.glob("*.gguf") if not is_regular_file(p))


def models_dir_refusal(
    models_dir: Path, *, relocated: bool, apply: bool, assume_yes: bool
) -> str | None:
    """Why the models folder must not be cleaned, or None when it may.

    Never the home folder or a filesystem root (a ``paths.modelsDir`` typo away). In a
    relocated folder, deleting without confirmation (``--apply -y``) needs the
    ``.polder-models`` marker that ``tools/download-models.py`` writes there.
    """
    from polder_sdk.paths import MODELS_MARKER_NAME

    resolved = models_dir.resolve()
    try:
        home = Path.home().resolve()
    except RuntimeError:
        home = None
    if resolved == home or resolved == Path(resolved.anchor):
        return f"refusing to clean {models_dir}: it is your home folder or a filesystem root"
    if relocated and apply and assume_yes and not (models_dir / MODELS_MARKER_NAME).is_file():
        return (
            f"refusing --apply -y in {models_dir}: it has no {MODELS_MARKER_NAME} marker, so "
            "nothing shows Polder downloaded its models there. Run without -y to confirm each "
            "file, or let tools/download-models.py download into it once to mark it."
        )
    return None


def remove_model_file(path: Path, *, apply: bool, assume_yes: bool) -> None:
    """Delete one GGUF file, checked again right before: never a folder or a link."""
    if not apply:
        return
    if not is_regular_file(path):
        print(f"  [skip] {path}: not a regular file")
        return
    if not assume_yes and not confirm(f"  delete {path}?"):
        print(f"  [skip] {path}")
        return
    path.unlink()
    print(f"  [deleted] {path}")


def old_llama_installs(llama: dict[str, Any]) -> list[Path]:
    raw = Path(str(llama.get("install_dir") or "runtime/llama.cpp")).expanduser()
    root = raw if raw.is_absolute() else REPO_ROOT / raw
    if not root.is_dir():
        return []
    try:
        active = json.loads((root / "active.json").read_text(encoding="utf-8")).get("dir")
    except (OSError, ValueError, AttributeError):
        print(f"  ({root / 'active.json'} missing; not judging installs without it)")
        return []
    return sorted(
        d for d in root.iterdir() if d.is_dir() and not d.is_symlink() and d.name != active
    )


def superseded_hf_dirs(models: dict[str, Any]) -> list[Path]:
    cache = hf_cache_dir()
    superseded = (models.get("superseded") or {}).get("hf") or []
    hits = [cache / ("models--" + str(repo).replace("/", "--")) for repo in superseded]
    return [d for d in hits if d.is_dir()]


def confirm(prompt: str) -> bool:
    return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")


def remove(path: Path, *, apply: bool, assume_yes: bool) -> None:
    if not apply:
        return
    if not assume_yes and not confirm(f"  delete {path}?"):
        print(f"  [skip] {path}")
        return
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()
    print(f"  [deleted] {path}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Report (and with --apply remove) model and runtime files no longer used.",
    )
    parser.add_argument("--apply", action="store_true", help="delete (default: dry run)")
    parser.add_argument("-y", "--yes", action="store_true", help="skip per-item confirmation")
    args = parser.parse_args(argv)

    models = _load_yaml(MODELS_YAML)
    llama = _load_yaml(LLAMA_YAML)
    try:
        relocated = relocated_models_dir()
    except ValueError as exc:
        print(f"[cleanup] ERROR: {exc}", file=sys.stderr)
        return 1
    if relocated is not None:
        # The Hugging Face cache that download-models.py filled lives under the models too.
        os.environ.setdefault("HF_HOME", str(relocated / "huggingface"))
    print(
        f"[cleanup] mode: {'APPLY' if args.apply else 'DRY RUN (nothing is deleted; use --apply)'}"
    )

    models_dir = relocated or MODELS_DIR
    refusal = models_dir_refusal(
        models_dir, relocated=relocated is not None, apply=args.apply, assume_yes=args.yes
    )
    if refusal:
        print(f"[cleanup] ERROR: {refusal}", file=sys.stderr)
        return 1

    print(f"\n[1] {models_dir}: GGUF files without an entry in tools/models.yaml")
    orphans = orphan_ggufs(models, relocated)
    if not orphans:
        print("  (none)")
    for path in orphans:
        print(f"  {fmt_gb(path.stat().st_size)}  {path}")
        remove_model_file(path, apply=args.apply, assume_yes=args.yes)
    for path in irregular_ggufs(models_dir):
        print(f"  note: {path} is not a regular file; left alone")

    print("\n[2] llama.cpp installs other than the active one")
    installs = old_llama_installs(llama)
    if not installs:
        print("  (none)")
    for path in installs:
        print(f"  {fmt_gb(dir_size(path))}  {path}")
        remove(path, apply=args.apply, assume_yes=args.yes)

    print(f"\n[3] Hugging Face cache ({hf_cache_dir()}): superseded.hf repositories")
    hf_dirs = superseded_hf_dirs(models)
    if not hf_dirs:
        print("  (none)")
    for path in hf_dirs:
        print(f"  {fmt_gb(dir_size(path))}  {path.name}")
        remove(path, apply=args.apply, assume_yes=args.yes)

    print("\n[4] Ollama: suggestions only, never run here")
    tags = (models.get("superseded") or {}).get("ollama") or []
    if not tags:
        print("  (none)")
    for tag in tags:
        print(f"  ollama rm {tag}")
    if tags:
        print("  Check first that no agent config or profile still references the tag.")

    if not args.apply:
        print("\n[cleanup] dry run done. Re-run with --apply to delete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
