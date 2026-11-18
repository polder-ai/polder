"""The scanner does not follow a Windows junction out of the corpus (#53).

On Windows ``DirEntry.is_dir(follow_symlinks=False)`` is True for a junction (a junction is not
a symlink to Python), so without an explicit check the scan walks through it into whatever
folder it points at. The tests create a real junction in a temporary folder.
"""

import sys
from pathlib import Path

import pytest

from polder_agent_filesystem.config import SourceRootConfig, SourcesConfig
from polder_agent_filesystem.fetcher.filesystem_fetcher import scan_root

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")


@pytest.fixture
def corpus_with_junction(tmp_path) -> Path:
    import _winapi

    corpus = tmp_path / "corpus"
    outside = tmp_path / "outside"
    corpus.mkdir()
    outside.mkdir()
    (corpus / "inside.txt").write_text("in the corpus", encoding="utf-8")
    (outside / "secret.txt").write_text("outside the corpus", encoding="utf-8")
    _winapi.CreateJunction(str(outside), str(corpus / "link"))
    return corpus


def _scan(corpus: Path, follow: bool) -> list[str]:
    sources = SourcesConfig(
        roots=[SourceRootConfig(key="c", path=str(corpus), enabled=True)],
        follow_symlinks=follow,
    )
    files = scan_root(sources.roots[0], sources, {"txt"})
    return sorted(f.relpath.replace("\\", "/") for f in files)


def test_a_junction_is_not_followed_by_default(corpus_with_junction):
    assert _scan(corpus_with_junction, follow=False) == ["inside.txt"]


def test_follow_symlinks_also_follows_a_junction(corpus_with_junction):
    assert _scan(corpus_with_junction, follow=True) == ["inside.txt", "link/secret.txt"]
