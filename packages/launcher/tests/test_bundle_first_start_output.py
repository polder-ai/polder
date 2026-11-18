"""A bundle's first start prints setup's lines with the default ``print`` output.

``_prepare_packaged_install`` redirects stdout while setup runs. With the default ``ctx.out``
(``print``) handing each line straight back to the redirected stdout recursed on the first line
setup printed, so every first start of a bundle crashed. The other launcher tests pass a
capturing ``out`` and never saw it.
"""

from __future__ import annotations

import pytest

from polder_launcher import cli
from polder_launcher.cli import Context
from polder_launcher.layout import load_installation

from .test_layout_bundle import (  # the same bundle and helpers as the other first-start tests
    _bundle_with_setup,
    _failing_preflight,
    _start_args,
    user,  # noqa: F401  (pytest fixture)
)


def test_a_first_start_prints_setup_lines_with_the_default_output(
    tmp_path,
    user,  # noqa: F811  (the fixture imported above)
    capsys: pytest.CaptureFixture[str],
):
    root = _bundle_with_setup(tmp_path / "Pölder app")
    installation = load_installation(env=user, cwd=root, module_file=root / "x.py")
    ctx = Context(load=lambda: installation, run=_failing_preflight)  # out defaults to print

    assert cli.cmd_start(_start_args(), ctx) == cli.EXIT_FAILED  # the preflight stops it

    out = capsys.readouterr().out
    assert f"Your Polder data: {installation.data_dir}" in out
    assert "[setup] created" in out
