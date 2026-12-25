"""Tests for polder_sdk.net."""

import pytest

from polder_sdk.net import is_loopback, require_loopback, without_llama_arg_env


@pytest.mark.parametrize(
    "host", ["127.0.0.1", "127.8.9.10", "::1", "[::1]", "localhost", "LOCALHOST"]
)
def test_loopback_hosts(host: str) -> None:
    assert is_loopback(host)
    assert require_loopback(host, "demo") == host


@pytest.mark.parametrize("host", ["0.0.0.0", "192.0.2.10", "::", "example.test", "", None])
def test_non_loopback_hosts(host: str | None) -> None:
    assert not is_loopback(host)


def test_require_loopback_names_the_service() -> None:
    with pytest.raises(ValueError, match="the rerank service"):
        require_loopback("0.0.0.0", "rerank")


def test_without_llama_arg_env_drops_every_case_of_the_prefix() -> None:
    env = {
        "LLAMA_ARG_CACHE_DISK": "1",
        "llama_arg_tools": "all",
        "Llama_Arg_Port": "1",
        "LLAMA_API_KEY": "kept",
        "LLAMA_ARGS": "kept",
        "PATH": "/usr/bin",
    }

    assert without_llama_arg_env(env) == {
        "LLAMA_API_KEY": "kept",
        "LLAMA_ARGS": "kept",
        "PATH": "/usr/bin",
    }


def test_without_llama_arg_env_returns_a_copy() -> None:
    env = {"LLAMA_ARG_THREADS": "4", "HOME": "/home/example"}

    result = without_llama_arg_env(env)
    result["EXTRA"] = "1"

    assert env == {"LLAMA_ARG_THREADS": "4", "HOME": "/home/example"}
