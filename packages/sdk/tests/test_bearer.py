"""polder_sdk.bearer: the shared bearer-token middleware (document-tools, filesystem projects).

The document-tools behavior (protect everything but exact exempt paths) is covered end to end by
services/document-tools/tests/test_service_token.py. These tests pin the path-prefix mode the
filesystem agent uses for /projects, and the 503 for a missing token.
"""

from __future__ import annotations

import hmac
from typing import Any

import pytest

from polder_sdk.bearer import REFUSAL_BODY, BearerTokenMiddleware, read_token

TOKEN = "test-only-projects-token-0123"
ENV = "POLDER_EXAMPLE_TOKEN"


class _App:
    """Records whether it was reached; never reads the body itself."""

    def __init__(self) -> None:
        self.reached: list[str] = []

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        self.reached.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


async def _call(
    middleware: BearerTokenMiddleware, path: str, headers: list[tuple[bytes, bytes]] | None = None
) -> tuple[int, dict[bytes, bytes], bytes]:
    async def receive() -> dict[str, Any]:
        pytest.fail("the middleware must never read a body")

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {"type": "http", "method": "PUT", "path": path, "headers": headers or []}
    await middleware(scope, receive, send)
    return sent[0]["status"], dict(sent[0]["headers"]), sent[1]["body"]


def _bearer(token: str) -> list[tuple[bytes, bytes]]:
    return [(b"authorization", f"Bearer {token}".encode())]


def _projects(app: _App, token: str | None = TOKEN) -> BearerTokenMiddleware:
    return BearerTokenMiddleware(
        app,
        token=lambda: token,
        path_prefix="/projects",
        unavailable_detail="projects_unavailable",
    )


# --- path prefix ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    ["/projects", "/projects/", "/projects/x/documents/y", "//projects/x", "/Projects/x"],
)
async def test_the_prefix_and_everything_below_it_need_the_token(path: str) -> None:
    app = _App()
    status, headers, body = await _call(_projects(app), path)
    assert (status, body) == (401, REFUSAL_BODY)
    assert headers[b"www-authenticate"] == b"Bearer"
    assert app.reached == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/search", "/healthz", "/projectsx", "/media/abc", "/"])
async def test_paths_outside_the_prefix_pass_without_a_token(path: str) -> None:
    app = _App()
    status, _, _ = await _call(_projects(app), path)
    assert status == 200
    assert app.reached == [path]


@pytest.mark.asyncio
async def test_the_right_token_reaches_the_app() -> None:
    app = _App()
    status, _, body = await _call(_projects(app), "/projects/x", _bearer(TOKEN))
    assert (status, body) == (200, b"ok")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        _bearer("wrong-but-well-formed-token"),
        [(b"authorization", b"Basic dXNlcjpwYXNz")],
        [(b"authorization", b"Bearer")],
        _bearer(TOKEN) + _bearer(TOKEN),
    ],
    ids=["wrong", "basic", "scheme-only", "twice"],
)
async def test_a_wrong_token_is_refused(headers: list[tuple[bytes, bytes]]) -> None:
    app = _App()
    status, _, body = await _call(_projects(app), "/projects/x", headers)
    assert (status, body) == (401, REFUSAL_BODY)
    assert app.reached == []


# --- no configured token -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_without_a_configured_token_the_prefix_answers_503_even_with_a_bearer() -> None:
    app = _App()
    status, headers, body = await _call(_projects(app, token=None), "/projects/x", _bearer(TOKEN))
    assert (status, body) == (503, b'{"detail":"projects_unavailable"}')
    assert b"www-authenticate" not in headers
    assert app.reached == []


@pytest.mark.asyncio
async def test_without_unavailable_detail_a_missing_token_is_the_same_401() -> None:
    app = _App()
    middleware = BearerTokenMiddleware(app, token=lambda: None, exempt_paths=frozenset({"/h"}))
    assert (await _call(middleware, "/x", _bearer(TOKEN)))[0] == 401
    assert (await _call(middleware, "/h"))[0] == 200


# --- misc ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_token_is_compared_in_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[bytes, bytes]] = []
    original = hmac.compare_digest

    def spy(a: bytes, b: bytes) -> bool:
        calls.append((a, b))
        return original(a, b)

    monkeypatch.setattr(hmac, "compare_digest", spy)
    await _call(_projects(_App()), "/projects/x", _bearer(TOKEN))
    assert calls == [(TOKEN.encode(), TOKEN.encode())]


@pytest.mark.parametrize("prefix", ["projects", "/", "//"])
def test_a_prefix_must_be_an_absolute_path_below_the_root(prefix: str) -> None:
    with pytest.raises(ValueError, match="path_prefix"):
        BearerTokenMiddleware(_App(), token=lambda: TOKEN, path_prefix=prefix)


def test_the_repr_never_shows_the_token() -> None:
    assert TOKEN not in repr(_projects(_App()))


@pytest.mark.parametrize(
    ("value", "expected"),
    [(TOKEN, TOKEN), (f"  {TOKEN}\n", TOKEN), ("short", None), ("bad token with spaces!", None)],
)
def test_read_token_accepts_only_well_formed_tokens(value: str, expected: str | None) -> None:
    assert read_token(ENV, {ENV: value}) == expected
    assert read_token(ENV, {}) is None
