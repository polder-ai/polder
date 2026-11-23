"""Tests for tools/admin-url.py: a one-time admin sign-in link from the gateway's token.

Every test builds its own project root in a temporary directory; nothing reads the checkout's
polder.yaml or data/.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

TOOL = Path(__file__).resolve().parent.parent / "admin-url.py"
TOKEN = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0U1v"  # gitleaks:allow (synthetic test token)


def _load() -> ModuleType:
    # The file name has a hyphen, so a plain import cannot reach it.
    spec = importlib.util.spec_from_file_location("admin_url", TOOL)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


admin_url = _load()


def _clean_env() -> dict[str, str]:
    """The test process's environment without POLDER_* variables, for the CLI runs."""
    return {k: v for k, v in os.environ.items() if not k.startswith("POLDER_")}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A project root with only the root marker, as the gateway would find it."""
    (tmp_path / "profiles").mkdir()
    return tmp_path


def assert_link(url: str, port: int, token: str = TOKEN, scheme: str = "http") -> None:
    """``url`` is a sign-in link on 127.0.0.1:``port`` with a fresh code for ``token``."""
    prefix = f"{scheme}://127.0.0.1:{port}/admin/claim?code="
    assert url.startswith(prefix)
    code = url[len(prefix) :]
    assert token not in url
    version, iat, nonce, mac = code.split(".")
    assert version == "v1"
    assert abs(int(iat) - time.time()) < 60
    assert re.fullmatch(r"[A-Za-z0-9_-]{16,64}", nonce)
    expected = hmac.new(token.encode(), f"claim|{iat}|{nonce}".encode(), hashlib.sha256)
    assert mac == base64.urlsafe_b64encode(expected.digest()).rstrip(b"=").decode()


def write_token(path: Path, token: str = TOKEN) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{token}\n", encoding="utf-8")


def test_reads_the_token_next_to_the_default_database(root: Path) -> None:
    write_token(root / "data" / "admin-token")
    assert_link(admin_url.admin_url({}, root), 3000)


def test_finds_the_root_from_a_subdirectory(root: Path) -> None:
    write_token(root / "data" / "admin-token")
    nested = root / "apps" / "api"
    nested.mkdir(parents=True)
    assert_link(admin_url.admin_url({}, nested), 3000)


def test_follows_polder_yaml_port_and_database_path(root: Path) -> None:
    (root / "polder.yaml").write_text(
        "# platform\n"
        "api:\n"
        "  host: 127.0.0.1\n"
        "  port: 3100  # gateway\n"
        "  services:\n"
        "    fusion:\n"
        "      port: 9\n"
        "threads:\n"
        '  databasePath: "state/threads.db"\n',
        encoding="utf-8",
    )
    write_token(root / "state" / "admin-token")
    assert_link(admin_url.admin_url({}, root), 3100)


def test_reads_one_line_mappings_and_env_references(root: Path) -> None:
    (root / "polder.yaml").write_text(
        "api: {port: ${GATEWAY_PORT:-3200}}\nthreads: {databasePath: ${STATE}/threads.db}\n",
        encoding="utf-8",
    )
    write_token(root / "var" / "admin-token")
    url = admin_url.admin_url({"STATE": str(root / "var")}, root)
    assert_link(url, 3200)


def test_environment_wins_over_the_file(
    root: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    (root / "polder.yaml").write_text("api:\n  port: 3100\n", encoding="utf-8")
    data_dir = tmp_path_factory.mktemp("data-dir")
    write_token(data_dir / "admin-token")
    env = {"POLDER_DATA_DIR": str(data_dir), "POLDER_API_PORT": "3300"}
    assert_link(admin_url.admin_url(env, root), 3300)


def test_polder_admin_token_needs_no_file(root: Path) -> None:
    other = "Z" * 40
    url = admin_url.admin_url({"POLDER_ADMIN_TOKEN": other}, root)
    assert_link(url, 3000, token=other)


def test_polder_config_points_at_another_file(root: Path) -> None:
    (root / "elsewhere.yaml").write_text("api:\n  port: 3400\n", encoding="utf-8")
    write_token(root / "data" / "admin-token")
    url = admin_url.admin_url({"POLDER_CONFIG": "elsewhere.yaml"}, root)
    assert url.startswith("http://127.0.0.1:3400/")
    with pytest.raises(admin_url.AdminUrlError, match="does not exist"):
        admin_url.admin_url({"POLDER_CONFIG": "missing.yaml"}, root)


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        (lambda r: None, "no admin token at"),
        (lambda r: write_token(r / "data" / "admin-token", "short"), "is not valid"),
        (
            lambda r: (r / "polder.yaml").write_text(
                "threads:\n  databasePath: ':memory:'\n", encoding="utf-8"
            ),
            "in memory",
        ),
    ],
)
def test_explains_why_there_is_no_link(
    root: Path, setup: Callable[[Path], object], message: str
) -> None:
    setup(root)
    with pytest.raises(admin_url.AdminUrlError, match=message):
        admin_url.admin_url({}, root)


def test_cli_prints_the_link_to_stdout_only(root: Path) -> None:
    write_token(root / "data" / "admin-token")
    result = subprocess.run(
        [sys.executable, str(TOOL)],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_clean_env(),
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout.endswith("\n")
    assert result.stdout.count("\n") == 1
    assert_link(result.stdout.strip(), 3000)
    # The link came from the file: one line on stderr about the gateway's memory-token mode.
    assert result.stderr == f"admin-url: {admin_url.MEMORY_MODE_NOTE}\n"


def test_cli_adds_no_note_for_a_token_from_the_environment(root: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(TOOL)],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**_clean_env(), "POLDER_ADMIN_TOKEN": TOKEN},
        check=False,
    )
    assert result.returncode == 0
    assert_link(result.stdout.strip(), 3000)
    assert result.stderr == ""


def test_cli_exits_1_with_the_reason_on_stderr(root: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(TOOL)],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_clean_env(),
        check=False,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert "no admin token at" in result.stderr


def test_claim_code_matches_the_gateway_test_vector() -> None:
    # The same vector is pinned in apps/api/src/admin/admin-session.service.spec.ts.
    code = admin_url.claim_code("A" * 43, now=1794657600, nonce="bm9uY2Utbm9uY2Utbm9uY2U")
    assert (
        code == "v1.1794657600.bm9uY2Utbm9uY2Utbm9uY2U.VZ1GDBLrKRxiUwkPJAi3tJz28-qjr_-CRmHoMcJmQ-I"
    )
    assert admin_url.CLAIM_CODE_TTL_S == 300


def test_every_run_prints_a_new_code(root: Path) -> None:
    write_token(root / "data" / "admin-token")
    assert admin_url.admin_url({}, root) != admin_url.admin_url({}, root)


@pytest.mark.parametrize(
    ("config", "env"),
    [
        ("api:\n  tls:\n    certPath: certs/server.crt\n    keyPath: certs/server.key\n", {}),
        ("identity:\n  requireHttps: true\n", {}),
        ("", {"POLDER_IDENTITY_REQUIRE_HTTPS": "true"}),
        ("", {"POLDER_API_TLS_CERT_PATH": "certs/server.crt"}),
    ],
)
def test_prints_https_when_the_gateway_serves_or_requires_it(
    root: Path, config: str, env: dict[str, str]
) -> None:
    (root / "polder.yaml").write_text(config, encoding="utf-8")
    write_token(root / "data" / "admin-token")
    assert_link(admin_url.admin_url(env, root), 3000, scheme="https")


@pytest.mark.parametrize(
    "config",
    [
        "identity:\n  requireHttps: false\napi:\n  port: 3000\n",
        "api:\n  # tls:\n  #   certPath: x\n  port: 3000\n",
        "api:\n  tls: null\n",
    ],
)
def test_prints_http_otherwise(root: Path, config: str) -> None:
    (root / "polder.yaml").write_text(config, encoding="utf-8")
    write_token(root / "data" / "admin-token")
    assert_link(admin_url.admin_url({}, root), 3000)


def test_reads_the_config_in_the_data_directory(
    root: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    data_dir = tmp_path_factory.mktemp("polder-data")
    (data_dir / "config").mkdir()
    (data_dir / "config" / "polder.yaml").write_text("api:\n  port: 3500\n", encoding="utf-8")
    (root / "polder.yaml").write_text("api:\n  port: 3100\n", encoding="utf-8")
    write_token(data_dir / "admin-token")
    assert_link(admin_url.admin_url({"POLDER_DATA_DIR": str(data_dir)}, root), 3500)


def _run_cli(
    cwd: Path, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(TOOL)],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**_clean_env(), **(extra_env or {})},
        check=False,
    )


def test_cli_points_an_installed_polder_at_the_launcher(root: Path) -> None:
    (root / "bundle.json").write_text("{}\n", encoding="utf-8")
    result = _run_cli(root)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "no admin token at" in result.stderr
    assert "Polder.command" in result.stderr
    assert "Polder.cmd" in result.stderr


def test_cli_gives_no_launcher_hint_in_a_checkout(root: Path) -> None:
    result = _run_cli(root)
    assert result.returncode == 1
    assert "no admin token at" in result.stderr
    assert "Polder.command" not in result.stderr
    assert "Polder.cmd" not in result.stderr


def test_cli_gives_no_launcher_hint_when_the_data_folder_is_set(
    root: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    (root / "bundle.json").write_text("{}\n", encoding="utf-8")
    data_dir = tmp_path_factory.mktemp("polder-data")
    result = _run_cli(root, {"POLDER_DATA_DIR": str(data_dir)})
    assert result.returncode == 1
    assert "no admin token at" in result.stderr
    assert "Polder.command" not in result.stderr
    assert "Polder.cmd" not in result.stderr
