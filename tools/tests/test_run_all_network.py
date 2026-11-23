"""run-all's network hardening (#53).

- Every child gets the loopback names in NO_PROXY/no_proxy, appended to what the environment
  already lists, so traffic between the services never goes to a proxy.
- The reverse proxy starts only with sign-in on: it puts the gateway on the network, where the
  anonymous single-user identity would let every visitor act as any user.

    uv run pytest tools/tests/test_run_all_network.py -q
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent


def _load_run_all():
    # The file name has a hyphen, so a plain import cannot reach it. Reuse the module another
    # test file loaded: run-all keeps module state (the active profile) on it.
    if "run_all" in sys.modules:
        return sys.modules["run_all"]
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    spec = importlib.util.spec_from_file_location("run_all", TOOLS_DIR / "run-all.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


run_all = _load_run_all()

LOOPBACK = "127.0.0.1,localhost,::1"


# --- NO_PROXY --------------------------------------------------------------------------------


@pytest.mark.parametrize("windows", [False, True])
def test_the_loopback_names_are_added_to_an_empty_environment(monkeypatch, windows) -> None:
    monkeypatch.setattr(run_all, "IS_WINDOWS", windows)

    env = run_all.with_loopback_no_proxy({"PATH": "/usr/bin"})

    assert env["NO_PROXY"] == LOOPBACK
    assert env["PATH"] == "/usr/bin"
    assert ("no_proxy" in env) is not windows
    if not windows:
        assert env["no_proxy"] == LOOPBACK


def test_existing_entries_are_kept_in_order_without_duplicates(monkeypatch) -> None:
    monkeypatch.setattr(run_all, "IS_WINDOWS", False)

    env = run_all.with_loopback_no_proxy(
        {"NO_PROXY": "intranet.example.test, localhost", "no_proxy": "192.0.2.0/24,localhost"}
    )

    expected = "intranet.example.test,localhost,192.0.2.0/24,127.0.0.1,::1"
    assert env["NO_PROXY"] == expected
    assert env["no_proxy"] == expected


def test_on_windows_a_lowercase_spelling_is_merged_into_no_proxy(monkeypatch) -> None:
    monkeypatch.setattr(run_all, "IS_WINDOWS", True)

    env = run_all.with_loopback_no_proxy({"no_proxy": "intranet.example.test"})

    assert env == {"NO_PROXY": f"intranet.example.test,{LOOPBACK}"}


def test_the_input_is_not_changed(monkeypatch) -> None:
    monkeypatch.setattr(run_all, "IS_WINDOWS", False)
    original = {"NO_PROXY": "intranet.example.test"}

    run_all.with_loopback_no_proxy(original)

    assert original == {"NO_PROXY": "intranet.example.test"}


class _FakePopen:
    def __init__(self, cmd: list[str], **kwargs: Any) -> None:
        self.cmd = cmd
        self.kwargs = kwargs
        self.stdout: list[str] = []
        self.pid = 4242

    def poll(self) -> int | None:
        return None


def test_a_started_service_gets_no_proxy_also_over_its_own_env(monkeypatch) -> None:
    started: list[_FakePopen] = []

    def fake_popen(cmd, **kwargs):
        started.append(_FakePopen(cmd, **kwargs))
        return started[-1]

    monkeypatch.setattr(run_all.subprocess, "Popen", fake_popen)
    # Pin the input: a developer shell can set a lowercase no_proxy (common on company Macs), and
    # run-all merges both spellings, so start from a clean slate. Delete the lowercase name first:
    # on Windows both names are one variable.
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setenv("NO_PROXY", "intranet.example.test")
    service = run_all.Service(
        "fusion",
        run_all.ResolvedCommand(
            cmd=[sys.executable, "-c", "pass"],
            cwd=TOOLS_DIR,
            # A service's own env block must not drop the loopback names either.
            env={"NO_PROXY": "other.example.test", "POLDER_FUSION_PORT": "8001"},
        ),
    )

    assert service.start()

    env = started[0].kwargs["env"]
    assert env["NO_PROXY"].split(",") == ["other.example.test", "127.0.0.1", "localhost", "::1"]
    assert env["POLDER_FUSION_PORT"] == "8001"
    if not run_all.IS_WINDOWS:
        assert env["no_proxy"] == env["NO_PROXY"]


# --- NO_PROXY from .env (#103) -------------------------------------------------------------

INTRANET = "llm.intranet.example.test"


@pytest.fixture
def started_no_proxy(monkeypatch) -> None:
    """The NO_PROXY run-all's main() sets before it loads .env: the shell's entries + loopback."""
    monkeypatch.setattr(run_all, "IS_WINDOWS", False)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.setenv("NO_PROXY", f"shell.example.test,{LOOPBACK}")
    monkeypatch.setenv("no_proxy", f"shell.example.test,{LOOPBACK}")


@pytest.mark.parametrize("key", ["NO_PROXY", "no_proxy", "No_Proxy"])
def test_no_proxy_from_the_env_file_is_merged_after_the_loopback_names(
    tmp_path, started_no_proxy, key
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{key}={INTRANET},localhost\n", encoding="utf-8")

    run_all.load_env_file(env_file)

    expected = ["shell.example.test", "127.0.0.1", "localhost", "::1", INTRANET]
    assert run_all.os.environ["NO_PROXY"].split(",") == expected
    assert run_all.os.environ["no_proxy"] == run_all.os.environ["NO_PROXY"]
    if run_all.os.name != "nt":  # no third spelling of its own
        assert "No_Proxy" not in run_all.os.environ


def test_every_child_gets_the_no_proxy_from_the_env_file(tmp_path, started_no_proxy) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"NO_PROXY={INTRANET}\n", encoding="utf-8")
    run_all.load_env_file(env_file)

    env = run_all.child_env(
        run_all.ResolvedCommand(cmd=["x"], cwd=tmp_path, env={"POLDER_FUSION_PORT": "8001"})
    )

    entries = env["NO_PROXY"].split(",")
    assert INTRANET in entries
    assert set(LOOPBACK.split(",")) <= set(entries)
    assert env["no_proxy"] == env["NO_PROXY"]


def test_other_variables_from_the_env_file_still_lose_to_the_shell(
    tmp_path, monkeypatch, started_no_proxy
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://shell-proxy.example.test:3128")
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"NO_PROXY={INTRANET}\nHTTPS_PROXY=http://file-proxy.example.test:3128\n",
        encoding="utf-8",
    )

    added = run_all.load_env_file(env_file)

    assert added == 0
    assert run_all.os.environ["HTTPS_PROXY"] == "http://shell-proxy.example.test:3128"
    assert INTRANET in run_all.os.environ["NO_PROXY"].split(",")


def test_on_windows_no_proxy_from_the_env_file_lands_in_no_proxy_only(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(run_all, "IS_WINDOWS", True)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setenv("NO_PROXY", LOOPBACK)
    env_file = tmp_path / ".env"
    env_file.write_text(f"no_proxy={INTRANET}\n", encoding="utf-8")

    run_all.load_env_file(env_file)

    assert run_all.os.environ["NO_PROXY"] == f"{LOOPBACK},{INTRANET}"
    if run_all.os.name != "nt":  # on a real Windows both spellings are one variable
        assert "no_proxy" not in run_all.os.environ


# --- The reverse proxy needs sign-in -------------------------------------------------------

_API = (
    "api:\n"
    "  host: 127.0.0.1\n"
    "  port: 3443\n"
    "  tls:\n"
    "    certPath: certs/site.crt\n"
    "    keyPath: certs/site.key\n"
    "  publicUrl: https://polder.example.test\n"
)


def _config(tmp_path: Path, identity: str) -> Path:
    path = tmp_path / "polder.yaml"
    path.write_text(_API + identity, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "identity",
    [
        "",
        "identity:\n  allowAnonymousIdentity: true\n",
        "identity:\n  keycloak:\n    enabled: false\n",
        "identity:\n  keycloak:\n    enabled: 'no'\n",
        "identity:\n  keycloak: true\n",
    ],
)
def test_the_proxy_refuses_to_start_without_sign_in(tmp_path, identity) -> None:
    with pytest.raises(ValueError, match=r"identity\.keycloak\.enabled is not true"):
        run_all.proxy_env(_config(tmp_path, identity), root=tmp_path)


@pytest.mark.parametrize("enabled", ["true", "'true'", "${POLDER_TEST_SIGN_IN}"])
def test_the_proxy_starts_with_sign_in(tmp_path, monkeypatch, enabled) -> None:
    monkeypatch.setenv("POLDER_TEST_SIGN_IN", "true")
    path = _config(tmp_path, f"identity:\n  keycloak:\n    enabled: {enabled}\n")

    env = run_all.proxy_env(path, root=tmp_path)

    assert env["POLDER_PUBLIC_HOST"] == "polder.example.test"


def test_the_prod_check_reports_the_missing_sign_in_before_any_build(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(run_all, "resolve_caddy", lambda: "/usr/bin/caddy")
    config = _config(tmp_path, "identity:\n  allowAnonymousIdentity: true\n")
    monkeypatch.setattr(run_all, "_platform_config", lambda: config)

    problem = run_all.check_prod_proxy_config([("proxy", {"type": "caddy"})])

    assert problem is not None
    assert "keycloak" in problem
