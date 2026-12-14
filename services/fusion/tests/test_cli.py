"""Tests for ``polder_fusion.cli``: the ``polder-fusion`` entry point."""

from __future__ import annotations

from typing import Any

import pytest

from polder_fusion import cli


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Capture ``uvicorn.run`` calls instead of serving."""
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(cli, "configure_logging", lambda: None)
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kwargs: calls.append(kwargs))
    return calls


def test_main_serves_on_the_configured_host_and_port(
    monkeypatch: pytest.MonkeyPatch, served: list[dict[str, Any]]
) -> None:
    monkeypatch.setenv("POLDER_FUSION_PORT", "9401")
    cli.main()
    assert served == [{"host": "127.0.0.1", "port": 9401, "log_level": "info"}]


def test_main_refuses_a_non_loopback_bind_address(
    monkeypatch: pytest.MonkeyPatch, served: list[dict[str, Any]]
) -> None:
    monkeypatch.setenv("POLDER_FUSION_HOST", "0.0.0.0")
    with pytest.raises(SystemExit, match="loopback"):
        cli.main()
    assert served == []


def test_main_reports_an_unknown_profile_as_invalid_configuration(
    monkeypatch: pytest.MonkeyPatch, served: list[dict[str, Any]]
) -> None:
    monkeypatch.setenv("POLDER_PROFILE", "no-such-profile")
    with pytest.raises(
        SystemExit, match=r"polder-fusion: invalid configuration: .*no-such-profile"
    ):
        cli.main()
    assert served == []
