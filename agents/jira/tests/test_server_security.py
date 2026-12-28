"""Regression tests for the two server fixes made during the port.

1. XSS: the HTML page inserted the answer, the issue summary, and the source URL with
   ``innerHTML`` and no escaping, so an issue summary such as ``<img src=x onerror=...>``
   (or a model answer echoing it) ran script in the operator's browser. The page now
   escapes every server-side value and renders results as text nodes only.
2. The async ``/v1/search`` endpoint ran the query embedding and the FAISS scan directly on the
   event loop, stalling every other request for as long as a search took. The blocking work
   now runs in a worker thread.

No model, index, or network is involved: search results are monkeypatched in.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from polder_agent_jira.config import (
    MediaConfig,
    PipelineConfig,
    Settings,
    StorageConfig,
    message_catalog,
)
from polder_agent_jira.server.app import create_app, render_page
from polder_sdk.locale import Catalog

PAYLOAD = '<img src=x onerror="alert(1)">'


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    return Settings(
        storage=StorageConfig(database_path=":memory:"),
        media=MediaConfig(dir=str(tmp_path / "media"), boilerplate_ref_threshold=0),
        **overrides,  # type: ignore[arg-type]
    )


def _page(tmp_path: Path, **overrides: object) -> str:
    client = TestClient(create_app(_settings(tmp_path, **overrides)))
    response = client.get("/")
    assert response.status_code == 200
    return response.text


def _script(page: str) -> str:
    """The inline page script (not the JSON data block)."""
    blocks = re.findall(r"<script>(.*?)</script>", page, flags=re.DOTALL)
    assert len(blocks) == 1
    return blocks[0]


# --- 1. XSS -----------------------------------------------------------------------


def test_the_configured_title_is_escaped(tmp_path: Path) -> None:
    page = _page(tmp_path, pipeline=PipelineConfig(name=PAYLOAD))
    assert PAYLOAD not in page
    assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in page


def test_catalog_text_is_escaped_in_the_markup(tmp_path: Path) -> None:
    english = message_catalog("en")
    hostile = Catalog(
        "en",
        {**english.messages, "server.ui.intro": PAYLOAD, "server.ui.placeholder": '"><b>x'},
    )
    page = render_page(_settings(tmp_path), hostile)
    assert PAYLOAD not in page
    assert '"><b>x' not in page
    assert "&quot;&gt;&lt;b&gt;x" in page


def test_script_text_cannot_close_its_script_tag(tmp_path: Path) -> None:
    english = message_catalog("en")
    breakout = "</script><script>alert(1)</script>"
    hostile = Catalog("en", {**english.messages, "server.ui.busy": breakout})
    page = render_page(_settings(tmp_path), hostile)

    assert breakout not in page
    data = re.search(
        r'<script id="ui-text" type="application/json">(.*?)</script>', page, flags=re.DOTALL
    )
    assert data is not None
    # The value survives intact for the script, just not as markup.
    assert json.loads(data.group(1))["busy"] == breakout


def test_results_are_rendered_as_text_never_as_html(tmp_path: Path) -> None:
    """Every answer, summary, chunk, and status reaches the DOM through textContent."""
    script = _script(_page(tmp_path))
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert sink not in script, f"HTML sink {sink} in the page script"
    assert "node.textContent = String(text)" in script


def test_the_page_script_asks_only_v1_routes(tmp_path: Path) -> None:
    script = _script(_page(tmp_path))
    assert re.findall(r"await post\('([^']+)'", script) == ["/v1/ask", "/v1/search"]


def test_links_only_leave_the_page_for_http_urls(tmp_path: Path) -> None:
    """A javascript: or data: URL in a source is rendered as plain text, not as a link."""
    script = _script(_page(tmp_path))
    assert re.findall(r"\.href\s*=\s*([^;]+);", script) == ["href"]
    assert "const href = safeHref(url);" in script
    assert "url.protocol === 'http:' || url.protocol === 'https:'" in script
    assert "rel = 'noopener noreferrer'" in script


def test_the_page_follows_the_configured_language(tmp_path: Path) -> None:
    dutch = _page(tmp_path, language="nl")
    assert '<html lang="nl">' in dutch
    assert message_catalog("nl").get("server.ui.ask_button") in dutch
    english = _page(tmp_path)
    assert '<html lang="en">' in english
    assert message_catalog("en").get("server.ui.ask_button") in english


# --- 2. /v1/search off the event loop ----------------------------------------------


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def test_search_runs_its_blocking_work_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import polder_agent_jira.rag.search as search_mod

    seen: list[tuple[bool, str]] = []

    def _blocking_search(**kwargs: object) -> list[dict]:
        seen.append((_on_event_loop(), threading.current_thread().name))
        return [{"issue_key": "PROJ-1", "chunk": "text", "score": 0.5}]

    monkeypatch.setattr(search_mod, "search", _blocking_search)
    client = TestClient(create_app(_settings(tmp_path)))

    body = client.post("/v1/search", json={"query": "anything"}).json()

    assert body["hits"][0]["extra"]["issue_key"] == "PROJ-1"
    assert len(seen) == 1
    on_loop, thread_name = seen[0]
    assert on_loop is False, "the FAISS/embedding search ran on the event loop"
    assert thread_name != threading.main_thread().name


def test_a_slow_search_does_not_block_other_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While one search blocks, /healthz on the same event loop still answers."""
    import polder_agent_jira.rag.search as search_mod

    release = threading.Event()
    entered = threading.Event()

    def _slow_search(**kwargs: object) -> list[dict]:
        entered.set()
        assert release.wait(timeout=10), "the test never released the search"
        return []

    monkeypatch.setattr(search_mod, "search", _slow_search)
    app = create_app(_settings(tmp_path))

    async def scenario() -> tuple[int, int]:
        import httpx

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            search = asyncio.create_task(client.post("/v1/search", json={"query": "slow"}))
            await asyncio.to_thread(entered.wait, 10)
            # With the old code the event loop itself was stuck inside the
            # search, so this request could not even start.
            health = await asyncio.wait_for(client.get("/healthz"), timeout=5)
            release.set()
            return health.status_code, (await search).status_code

    assert asyncio.run(scenario()) == (200, 200)
