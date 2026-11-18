"""Tests for the Hugging Face download CDN host on the allow-list of tools/download-models.py.

``huggingface.co/<repo>/resolve/<rev>/<file>`` redirects a file stored with Xet to a signed URL on
``us.aws.cdn.hf.co`` (issue #79). These tests keep that host allowed, refuse names that only look
like it, and follow the redirect chain through the production policy with a fake HTTPS handler:
no request leaves the process.
"""

from __future__ import annotations

import hashlib
import http.client
import importlib.util
import io
import sys
import urllib.request
import urllib.response
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent


def _load():
    # A name of its own, so this module does not replace the one test_download_models.py loads.
    spec = importlib.util.spec_from_file_location(
        "download_models_cdn", TOOLS_DIR / "download-models.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


dm = _load()

CDN_HOST = "us.aws.cdn.hf.co"
RESOLVE_URL = (
    "https://huggingface.co/example/tiny-model/resolve/"
    "0123456789abcdef0123456789abcdef01234567/tokenizer.json"
)
CDN_URL = f"https://{CDN_HOST}/xet-bridge-us/0123abcd/4567cdef?X-Amz-Signature=fake-signature"
PAYLOAD = b'{"tokenizer": "synthetic test payload"}'
PAYLOAD_SHA = hashlib.sha256(PAYLOAD).hexdigest()


@pytest.fixture(autouse=True)
def _no_token(monkeypatch):
    monkeypatch.delenv("HF_TOKEN", raising=False)


def test_the_cdn_host_is_on_the_allow_list():
    assert CDN_HOST in dm.ALLOWED_HOSTS


@pytest.mark.parametrize(
    "url",
    [
        CDN_URL,
        f"https://{CDN_HOST}/xet-bridge-us/0123abcd/4567cdef",
        f"https://{CDN_HOST.upper()}:443/xet-bridge-us/0123abcd/4567cdef",
    ],
)
def test_the_cdn_host_passes_the_per_hop_check(url):
    dm.NetworkPolicy().check(url)


@pytest.mark.parametrize(
    "url",
    [
        f"https://{CDN_HOST}.example.com/x",
        "https://cdn.hf.co.evil.example/x",
        "https://xcdn.hf.co/x",
        "https://us.aws.xcdn.hf.co/x",
        "https://evil-us.aws.cdn.hf.co.example.com/x",
        # Not observed in a redirect, so not allowed: a new name needs a security review.
        "https://cdn.hf.co/x",
        "https://aws.cdn.hf.co/x",
        "https://eu.aws.cdn.hf.co/x",
        f"https://x.{CDN_HOST}/x",
        # The scheme, port, and credentials rules hold for the CDN host too.
        f"http://{CDN_HOST}/x",
        f"https://{CDN_HOST}:8443/x",
        f"https://user:secret@{CDN_HOST}/x",  # hygiene: allow (URL credentials)
        f"ftp://{CDN_HOST}/x",
        # Spellings that look like the host but parse to another hostname (or to evil.example).
        f"https://{CDN_HOST}./x",
        f"https://{CDN_HOST}\\@evil.example/x",
        "https://us%2Eaws.cdn.hf.co/x",
        "https://xn--us-aws-cdn-hf-co-xyz.example/x",
        "https://us" + chr(0xFF0E) + "aws.cdn.hf.co/x",  # FULLWIDTH FULL STOP
        f"https://{CDN_HOST}:443@evil.example/x",
    ],
)
def test_look_alikes_of_the_cdn_host_are_refused(url):
    with pytest.raises(dm.HostRefused):
        dm.NetworkPolicy().check(url)


def test_the_token_never_goes_to_the_cdn_host():
    policy = dm.NetworkPolicy()
    assert policy.sends_token(RESOLVE_URL)
    assert not policy.sends_token(CDN_URL)


# ---------------------------------------------------------------------------
# The redirect chain, through the production policy and urllib's own redirect handling
# ---------------------------------------------------------------------------


class _FakeHttps(urllib.request.HTTPSHandler):
    """Answers HTTPS requests from memory: huggingface.co redirects, the CDN serves the body."""

    def __init__(self, location: str) -> None:
        super().__init__()
        self.location = location
        self.seen: list[tuple[str, str | None]] = []

    def https_open(self, req: urllib.request.Request) -> urllib.response.addinfourl:
        self.seen.append((req.full_url, req.get_header("Authorization")))
        headers = http.client.HTTPMessage()
        host = (req.host or "").lower()
        if host == "huggingface.co":
            headers["Location"] = self.location
            headers["Content-Length"] = "0"
            response = urllib.response.addinfourl(io.BytesIO(b""), headers, req.full_url, 302)
            response.msg = "Found"
            return response
        if host == CDN_HOST:
            headers["Content-Length"] = str(len(PAYLOAD))
            headers["ETag"] = '"cdn-v1"'
            response = urllib.response.addinfourl(io.BytesIO(PAYLOAD), headers, req.full_url, 200)
            response.msg = "OK"
            return response
        raise AssertionError(f"the fake HTTPS handler got a request for {host!r}")


@pytest.fixture
def fake_https(monkeypatch):
    """Route the downloader's HTTPS requests to a :class:`_FakeHttps` (a subclass replaces the
    default HTTPSHandler in ``build_opener``); the allow-list handler stays the production one."""
    handlers: list[_FakeHttps] = []
    real_build_opener = urllib.request.build_opener

    def build_opener(*args):
        return real_build_opener(*args, *handlers)

    monkeypatch.setattr(urllib.request, "build_opener", build_opener)

    def install(location: str) -> _FakeHttps:
        handler = _FakeHttps(location)
        handlers.append(handler)
        return handler

    return install


def _downloader() -> dm.Downloader:
    """The production network policy; no proxy, no sleeping between retries."""
    return dm.Downloader(proxies={}, retries=1, sleep=lambda _s: None, timeout=5)


def test_a_redirect_from_huggingface_to_the_cdn_is_followed(tmp_path, fake_https, monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "hf_example_token")
    https = fake_https(CDN_URL)
    dl = _downloader()
    assert dl.policy == dm.NetworkPolicy()

    part = tmp_path / "tokenizer.json.part"
    digest = dm.fetch_verified(
        dl, model="tiny", file="tokenizer.json", url=RESOLVE_URL, part=part, pin=PAYLOAD_SHA
    )

    assert digest == PAYLOAD_SHA
    assert part.read_bytes() == PAYLOAD
    assert [url for url, _ in https.seen] == [RESOLVE_URL, CDN_URL]
    (_, hub_auth), (_, cdn_auth) = https.seen
    assert hub_auth == "Bearer hf_example_token"
    assert cdn_auth is None, "the token never follows the redirect to the CDN"


def test_a_redirect_to_a_look_alike_of_the_cdn_is_refused(tmp_path, fake_https, capsys):
    https = fake_https(f"https://{CDN_HOST}.example.com/xet-bridge-us/0123abcd/4567cdef")
    dl = _downloader()

    part = tmp_path / "tokenizer.json.part"
    digest = dm.fetch_verified(
        dl, model="tiny", file="tokenizer.json", url=RESOLVE_URL, part=part, pin=PAYLOAD_SHA
    )

    assert digest is None
    assert [url for url, _ in https.seen] == [RESOLVE_URL]
    err = capsys.readouterr().err
    assert "redirect refused" in err
    assert f"{CDN_HOST}.example.com" in err
    assert not part.exists()
