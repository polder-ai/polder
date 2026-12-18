"""The codes tools/download-models.py gives a failed download (#261).

The setup wizard says a failed step in the page language from a code (``setup.job.errors.<code>``),
with the English message as the fallback. A ``failed`` event of ``--progress json`` carries the
code and its values, and a failure without a file is a ``{"error", "code", "params"}`` line.
tools/tests/test_setup_text_codes.py keeps the codes in step with the catalogs.

Offline: downloads go to the ``fake_hub`` fixture (conftest.py), a local HTTP server on 127.0.0.1.

    uv run pytest tools/tests/test_download_models_codes.py -q
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import sys
import textwrap
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location(
        "download_models_codes", TOOLS_DIR / "download-models.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


dm = _load()

PAYLOAD = bytes(range(256)) * 64
SHA = hashlib.sha256(PAYLOAD).hexdigest()
PATH = "/example/tiny-gguf/resolve/main/tiny.gguf"


@pytest.fixture(autouse=True)
def _checkout_mode(monkeypatch, tmp_path):
    for name in ("POLDER_DATA_DIR", "POLDER_CONFIG", "HF_HOME", "HF_HUB_CACHE", "HF_TOKEN"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setenv("POLDER_ROOT", str(tmp_path / "no-polder-root"))


def _entry(tmp_path, **overrides):
    raw = {
        "name": "tiny",
        "kind": "gguf",
        "repo_id": "example/tiny-gguf",
        "filename": "tiny.gguf",
        "target_path": "models/tiny.gguf",
        "sha256": SHA,
        "license": "Apache-2.0",
        **overrides,
    }
    return dm.parse_entry(raw, tmp_path)


def _downloader(hub, stream, *, hosts=("127.0.0.1",), retries=3):
    policy = dm.NetworkPolicy(
        endpoint=hub.url(""),
        hosts=frozenset(hosts),
        schemes=frozenset({"http"}),
        token_host="127.0.0.1",
        any_port=True,
    )
    return dm.Downloader(
        policy=policy,
        proxies={},
        retries=retries,
        backoff=1.0,
        timeout=5,
        sleep=lambda _s: None,
        progress=dm.Progress("json", stream),
    )


def _failed(stream: io.StringIO) -> dict:
    """The one ``failed`` event of a download."""
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    [failed] = [event for event in events if event["phase"] == "failed"]
    return failed


def test_a_refused_status_names_the_host_and_the_status(tmp_path, fake_hub):
    fake_hub.serve(PATH, PAYLOAD, failures=[404])
    stream = io.StringIO()

    assert not dm.download_gguf(
        _entry(tmp_path), allow_unpinned=False, downloader=_downloader(fake_hub, stream)
    )

    failed = _failed(stream)
    assert failed["code"] == "download_http_error"
    assert failed["params"] == {"host": "127.0.0.1", "status": 404}
    assert "HTTP 404" in failed["message"]


def test_a_gated_model_says_it_needs_a_token(tmp_path, fake_hub):
    fake_hub.serve(PATH, PAYLOAD, failures=[403])
    stream = io.StringIO()

    assert not dm.download_gguf(
        _entry(tmp_path), allow_unpinned=False, downloader=_downloader(fake_hub, stream)
    )

    failed = _failed(stream)
    assert failed["code"] == "download_gated"
    assert failed["params"]["status"] == 403


def test_a_server_that_keeps_failing_gives_the_last_cause_and_the_attempts(tmp_path, fake_hub):
    fake_hub.serve(PATH, PAYLOAD, failures=[503, 503, 503])
    stream = io.StringIO()

    assert not dm.download_gguf(
        _entry(tmp_path), allow_unpinned=False, downloader=_downloader(fake_hub, stream)
    )

    failed = _failed(stream)
    assert failed["code"] == "download_http_error"
    assert failed["params"] == {"host": "127.0.0.1", "status": 503, "attempts": 3}
    assert "gave up after 3" in failed["message"]


def test_a_connection_that_keeps_breaking_says_where_it_broke(tmp_path, fake_hub):
    fake_hub.serve(PATH, PAYLOAD, truncate=[5000, 5000, 5000])
    stream = io.StringIO()

    assert not dm.download_gguf(
        _entry(tmp_path), allow_unpinned=False, downloader=_downloader(fake_hub, stream)
    )

    failed = _failed(stream)
    assert failed["code"] == "download_connection_lost"
    assert failed["params"]["attempts"] == 3
    assert failed["params"]["done"] > 0


def test_a_wrong_checksum_gives_both_hashes(tmp_path, fake_hub):
    other = bytes(reversed(PAYLOAD))
    fake_hub.serve(PATH, other)
    stream = io.StringIO()

    assert not dm.download_gguf(
        _entry(tmp_path), allow_unpinned=False, downloader=_downloader(fake_hub, stream)
    )

    failed = _failed(stream)
    assert failed["code"] == "download_sha_mismatch"
    assert failed["params"] == {"expected": SHA, "actual": hashlib.sha256(other).hexdigest()}


def test_a_file_larger_than_expected_says_the_limit(tmp_path, fake_hub):
    fake_hub.serve(PATH, PAYLOAD)
    stream = io.StringIO()
    entry = _entry(tmp_path, size=100)

    assert not dm.download_gguf(
        entry, allow_unpinned=False, downloader=_downloader(fake_hub, stream)
    )

    failed = _failed(stream)
    assert failed["code"] == "download_too_large"
    assert failed["params"] == {"limit": 100}


def test_a_redirect_to_another_host_is_a_refused_address(tmp_path, fake_hub):
    fake_hub.redirect(PATH, fake_hub.url("/elsewhere", host="localhost"))
    stream = io.StringIO()

    assert not dm.download_gguf(
        _entry(tmp_path), allow_unpinned=False, downloader=_downloader(fake_hub, stream)
    )

    failed = _failed(stream)
    assert failed["code"] == "download_host_refused"
    assert failed["params"] == {"host": "localhost"}


@pytest.mark.parametrize(
    "url",
    [
        "https://[::1/x?X-Amz-Signature=secret",
        "https://user:pass@[::1/x?token=secret",
        "/relative/path?token=secret",
        "file:///x?token=secret",
    ],
)
def test_a_url_that_cannot_be_read_names_nothing_of_it(url):
    with pytest.raises(dm.HostRefused) as refused:
        dm.NetworkPolicy().check(url)

    assert refused.value.code == "download_url_malformed"
    assert refused.value.params == {}
    assert "secret" not in str(refused.value)


@pytest.mark.parametrize(
    "url",
    [
        "https://user:pass@example.com/x?token=secret",
        "http://example.com/x?token=secret",
        "https://huggingface.co:99999/x?token=secret",
        "https://example.com:8443/x?token=secret",
    ],
)
def test_a_refused_host_names_the_host_only(url):
    with pytest.raises(dm.HostRefused) as refused:
        dm.NetworkPolicy().check(url)

    assert refused.value.code == "download_host_refused"
    assert list(refused.value.params) == ["host"]
    assert "?" not in refused.value.params["host"]
    assert "secret" not in refused.value.params["host"]
    assert "pass" not in refused.value.params["host"]
    assert "secret" not in str(refused.value)


def test_an_unwritable_part_file_is_a_failed_event_with_the_path(tmp_path, fake_hub, monkeypatch):
    fake_hub.serve(PATH, PAYLOAD)
    entry = _entry(tmp_path)
    stream = io.StringIO()

    def refuse(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(dm, "open_part_file", refuse)

    assert not dm.download_gguf(
        entry, allow_unpinned=False, downloader=_downloader(fake_hub, stream)
    )

    failed = _failed(stream)
    assert failed["code"] == "download_cannot_write"
    assert failed["params"]["reason"] == "Permission denied"
    assert failed["params"]["path"].endswith("tiny.gguf.part")


def test_human_progress_stays_free_of_codes(tmp_path, fake_hub, capsys):
    fake_hub.serve(PATH, PAYLOAD, failures=[404])
    dl = _downloader(fake_hub, io.StringIO())
    dl.progress = dm.Progress("human")

    assert not dm.download_gguf(_entry(tmp_path), allow_unpinned=False, downloader=dl)

    out, err = capsys.readouterr()
    assert '"code"' not in out
    assert "HTTP 404" in err


def test_a_failed_event_without_a_code_stays_as_it_was():
    stream = io.StringIO()
    dm.Progress("json", stream).event("failed", model="m", file="f", message="odd")

    event = json.loads(stream.getvalue())
    assert "code" not in event
    assert "params" not in event


# ---------------------------------------------------------------------------
# A failure without a file: the step's own error line
# ---------------------------------------------------------------------------


def _error_lines(stream: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if '"error"' in line]


def test_progress_error_is_one_json_line_in_json_mode_and_nothing_in_human_mode(capsys):
    stream = io.StringIO()
    dm.Progress("json", stream).error("it broke", "models_config_error", detail="why")
    dm.Progress("human").error("it broke", "models_config_error", detail="why")

    assert _error_lines(stream) == [
        {"error": "it broke", "code": "models_config_error", "params": {"detail": "why"}}
    ]
    assert capsys.readouterr().out == ""


def test_an_unaccepted_license_is_an_error_line_naming_the_models(tmp_path, capsys):
    restricted = _entry(
        tmp_path,
        name="nc-model",
        license="CC-BY-NC-4.0",
        license_warning="Non-commercial use only.",
    )
    stream = io.StringIO()
    dl = dm.Downloader(proxies={}, progress=dm.Progress("json", stream))

    assert dm.cmd_download([restricted], accepted=[], allow_unpinned=False, downloader=dl) == 2

    [line] = _error_lines(stream)
    assert line["code"] == "download_license_refused"
    assert line["params"] == {"models": "nc-model"}
    assert "--accept-license" in capsys.readouterr().err


def test_a_download_that_does_not_fit_is_an_error_line_with_the_figures(
    tmp_path, monkeypatch, capsys
):
    entry = _entry(tmp_path, size=5_000_000_000)
    monkeypatch.setattr(
        dm.shutil,
        "disk_usage",
        lambda _path: type("Usage", (), {"total": 2, "used": 1, "free": 1_000_000_000})(),
    )
    stream = io.StringIO()
    dl = dm.Downloader(proxies={}, progress=dm.Progress("json", stream))

    assert dm.cmd_download([entry], accepted=[], allow_unpinned=False, downloader=dl) == 2

    [line] = _error_lines(stream)
    assert line["code"] == "download_no_space"
    assert line["params"]["needed_gb"] == 5.0
    assert line["params"]["free_gb"] == 1.0
    assert line["params"]["path"]
    assert "not enough free disk space" in capsys.readouterr().err


def test_main_reports_an_unusable_model_list_as_an_error_line(tmp_path, capsys):
    config = tmp_path / "models.yaml"
    config.write_text(
        textwrap.dedent(
            """
            models:
              - name: broken
                kind: gguf
            """
        ),
        encoding="utf-8",
    )

    assert dm.main(["download", "--config", str(config), "--progress", "json"]) == 1

    out, err = capsys.readouterr()
    [line] = [json.loads(text) for text in out.splitlines()]
    assert line["code"] == "models_config_error"
    assert "broken" in line["params"]["detail"]
    assert "[models] ERROR" in err
