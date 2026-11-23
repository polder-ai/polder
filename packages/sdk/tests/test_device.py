"""Tests for polder_sdk.device: thread counts and the macOS environment guards."""

import os
import urllib.request

import pytest

from polder_sdk import device


def test_macos_always_uses_one_thread(monkeypatch):
    monkeypatch.setattr(device, "IS_MACOS", True)
    assert device.safe_cpu_threads(0) == 1
    assert device.safe_cpu_threads(6) == 1


def test_configured_value_wins_elsewhere(monkeypatch):
    monkeypatch.setattr(device, "IS_MACOS", False)
    assert device.safe_cpu_threads(6) == 6


def test_auto_is_half_the_cores_capped_at_eight(monkeypatch):
    monkeypatch.setattr(device, "IS_MACOS", False)
    for cores, expected in [(12, 6), (32, 8), (2, 1), (1, 1), (None, 1)]:
        monkeypatch.setattr(device.os, "cpu_count", lambda c=cores: c)
        assert device.safe_cpu_threads(0) == expected, cores


def test_allow_duplicate_openmp_only_on_macos(monkeypatch):
    monkeypatch.delenv("KMP_DUPLICATE_LIB_OK", raising=False)
    device.allow_duplicate_openmp("linux")
    assert "KMP_DUPLICATE_LIB_OK" not in os.environ
    device.allow_duplicate_openmp("darwin")
    assert os.environ["KMP_DUPLICATE_LIB_OK"] == "TRUE"


def test_allow_duplicate_openmp_keeps_an_explicit_value(monkeypatch):
    monkeypatch.setenv("KMP_DUPLICATE_LIB_OK", "FALSE")
    device.allow_duplicate_openmp("darwin")
    assert os.environ["KMP_DUPLICATE_LIB_OK"] == "FALSE"


# --- macos_fork_safety (#103) ---------------------------------------------------------------

PROXY = "http://proxy.example.test:3128"
LOOPBACK = "127.0.0.1,localhost,::1"


@pytest.fixture
def environ(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """A private ``os.environ`` without any proxy variable or fork-safety flag."""
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.lower().endswith("_proxy")
        and name not in ("OBJC_DISABLE_INITIALIZE_FORK_SAFETY", "REQUEST_METHOD")
    }
    monkeypatch.setattr(os, "environ", env)
    return env


@pytest.mark.parametrize(
    ("proxies", "adds_no_proxy"),
    [
        ({"HTTPS_PROXY": PROXY}, False),
        ({"https_proxy": PROXY}, False),
        ({"NO_PROXY": LOOPBACK}, False),
        ({}, True),
        ({"HTTPS_PROXY": ""}, True),
        # An empty lowercase spelling cancels the uppercase one (lowercase wins).
        ({"HTTPS_PROXY": PROXY, "https_proxy": ""}, True),
        # As a CGI script urllib ignores HTTP_PROXY (CVE-2016-1000110).
        ({"HTTP_PROXY": PROXY, "REQUEST_METHOD": "GET"}, True),
    ],
    ids=[
        "https-proxy",
        "lowercase-https-proxy",
        "no-proxy-only",
        "none",
        "empty-https-proxy",
        "empty-lowercase-cancels-uppercase",
        "cgi-ignores-http-proxy",
    ],
)
def test_macos_fork_safety_sets_no_proxy_only_without_an_environment_proxy(
    environ: dict[str, str], proxies: dict[str, str], adds_no_proxy: bool
) -> None:
    environ.update(proxies)

    device.macos_fork_safety("darwin")

    assert environ["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] == "YES"
    for name, value in proxies.items():
        assert environ[name] == value
    if adds_no_proxy:
        assert environ["no_proxy"] == "*"
    else:
        assert "no_proxy" not in environ
    # Either way urllib (and httpx through it) never falls back to the macOS System Settings
    # lookup, which can crash after fork().
    assert urllib.request.getproxies_environment()


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_macos_fork_safety_does_nothing_elsewhere(environ: dict[str, str], platform: str) -> None:
    before = dict(environ)

    device.macos_fork_safety(platform)

    assert environ == before
