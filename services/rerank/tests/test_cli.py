"""Tests for the ``polder-rerank`` entry point."""

from __future__ import annotations

from typing import Any

import pytest

from polder_rerank import cli


def test_main_serves_the_app_on_the_configured_address(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))
    monkeypatch.setenv("POLDER_RERANK_PORT", "9123")

    cli.main()

    assert len(calls) == 1
    app, kwargs = calls[0]
    # Behind the loopback Host check (#53, polder_sdk.net.loopback_hosts_only).
    assert app.app is cli.app
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 9123


def test_main_refuses_a_non_loopback_host(monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    def _run(*_args: Any, **_kwargs: Any) -> None:
        nonlocal called
        called = True

    monkeypatch.setattr(cli.uvicorn, "run", _run)
    monkeypatch.setenv("POLDER_RERANK_HOST", "0.0.0.0")

    with pytest.raises(SystemExit, match="loopback"):
        cli.main()
    assert not called
