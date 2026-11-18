"""Tests for the ``polder-document-tools`` entry point."""

from __future__ import annotations

import pytest

from polder_document_tools import cli


def test_main_serves_the_app_on_the_configured_address(monkeypatch):
    calls = []
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_PORT", "9123")

    cli.main()

    assert len(calls) == 1
    app, kwargs = calls[0]
    # Behind the loopback Host check (#53, polder_sdk.net.loopback_hosts_only).
    assert app.app is cli.app
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 9123


def test_main_refuses_a_non_loopback_host(monkeypatch):
    called = []
    monkeypatch.setattr(cli.uvicorn, "run", lambda *_args, **_kwargs: called.append(True))
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_HOST", "0.0.0.0")

    with pytest.raises(SystemExit, match="loopback"):
        cli.main()
    assert not called
