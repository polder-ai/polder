"""The built-in web UI (GET /) is localized and XSS-safe.

Regression: the page script used to build each source item as an HTML string and assign it
with ``innerHTML``, interpolating the page title unescaped, so a page titled
``<img src=x onerror=...>`` ran script in the browser of whoever saw it as a source. Every
value placed in the markup is now HTML-escaped on the server, the strings for the script
travel as inert JSON, and the script sets data only as text.

The TestClient is used without its context manager, so the startup hook (embedding model
preload) never runs.
"""

from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient

from polder_agent_confluence.config import Settings, message_catalog
from polder_agent_confluence.server.app import create_app, render_ui, script_json

_PAYLOAD = "<script>alert(1)</script>"
_IMG_PAYLOAD = '"><img src=x onerror=alert(1)>'


def _page(settings: Settings) -> str:
    client = TestClient(create_app(settings))
    resp = client.get("/")
    assert resp.status_code == 200
    return resp.text


def _ui_strings(page: str) -> dict:
    match = re.search(r'<script type="application/json" id="ui-strings">(.*?)</script>', page, re.S)
    assert match, "the UI strings element is missing"
    return json.loads(match.group(1))


def test_the_configured_title_is_escaped() -> None:
    settings = Settings()
    settings.pipeline.name = _PAYLOAD + _IMG_PAYLOAD
    page = _page(settings)

    assert _PAYLOAD not in page
    assert "<img src=x" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert page.count("&lt;script&gt;") == 2  # <title> and the heading


def test_a_title_cannot_pull_other_values_into_the_page() -> None:
    settings = Settings()
    settings.pipeline.name = "__UI_STRINGS__ __SEND__"
    page = _page(settings)
    assert "<title>__UI_STRINGS__ __SEND__</title>" in page


def test_catalog_values_are_escaped_in_markup_and_inert_in_the_script() -> None:
    real = message_catalog("en")

    class _Hostile:
        language = "en"

        def get(self, key: str, /, **params) -> str:
            if key == "server.ui.html_lang":
                return real.get(key)
            return f"{_PAYLOAD}</script>{_IMG_PAYLOAD}"

    page = render_ui(Settings(), _Hostile())  # type: ignore[arg-type]

    assert _PAYLOAD not in page
    assert "<img src=x" not in page
    # Exactly the two script elements of the template: nothing closed or opened early.
    assert page.count("</script>") == 2
    assert _ui_strings(page)["sources_heading"] == f"{_PAYLOAD}</script>{_IMG_PAYLOAD}"


def test_the_page_script_asks_only_v1_routes() -> None:
    script = _page(Settings()).split("<script>", 1)[1]
    assert re.findall(r"""fetch\(["']([^"']+)""", script) == ["/v1/ask"]


@pytest.mark.parametrize(
    "header",
    [
        "### Leave\n\n",
        "### Leave\nLabels: hr, policy\n\n",
        "### Leave\nSection: Rules \u203a Days\nLabels: hr\nDate: 2026-03-01\n\n",
        "",
    ],
)
def test_the_preview_of_a_source_starts_with_its_text(header: str) -> None:
    script = _page(Settings()).split("<script>", 1)[1]
    found = re.search(r'function preview\(text\)\{return .*?\.replace\(/(.+?)/,""\)', script)
    assert found, "preview() strips no header"
    text = "First paragraph.\n\n### A heading of the page\n\nMore."
    assert re.sub(found.group(1), "", header + text, count=1) == text


@pytest.mark.parametrize("language", ["en", "nl"])
def test_a_long_wait_and_a_lost_connection_have_their_own_message(language: str) -> None:
    settings = Settings()
    settings.language = language
    page = _page(settings)
    script = page.split("<script>", 1)[1]
    strings = _ui_strings(page)

    assert re.search(r"setTimeout\(\(\)=>\{statusEl\.textContent=T\.long_wait;\}", script)
    assert "catch(e){showError(T.error_no_answer);}" in script
    assert strings["long_wait"] != strings["error_no_answer"]


def test_script_json_never_closes_the_script_element() -> None:
    text = script_json({"a": "</script><!-- & -->"})
    for char in "<>&":
        assert char not in text
    assert json.loads(text) == {"a": "</script><!-- & -->"}


def test_the_page_script_has_no_html_sinks() -> None:
    """Data reaches the page only through textContent and DOM nodes, never as markup."""
    page = _page(Settings())
    script = page.split("<script>", 1)[1]
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert sink not in script, sink
    assert "textContent" in script
    assert "replaceChildren" in script


@pytest.mark.parametrize("language", ["en", "nl"])
def test_the_page_follows_the_configured_language(language: str) -> None:
    settings = Settings()
    settings.language = language
    page = _page(settings)
    messages = message_catalog(language)

    assert f'<html lang="{language}">' in page
    assert messages.get("server.ui.answer_heading") in page
    strings = _ui_strings(page)
    assert strings["sources_heading"] == messages.get("server.ui.sources_heading")
    assert strings["timing_total"] == messages.get("server.ui.timing_total")


def test_the_messages_of_a_request_are_dutch_on_a_dutch_page() -> None:
    english, dutch = message_catalog("en"), message_catalog("nl")
    for key in ("sending", "error_request_failed", "error_no_answer", "long_wait"):
        assert dutch.get(f"server.ui.{key}") != english.get(f"server.ui.{key}")


def test_the_page_title_comes_from_the_configuration() -> None:
    settings = Settings()
    settings.pipeline.name = "Team wiki"
    page = _page(settings)
    assert "<title>Team wiki</title>" in page
    assert create_app(settings).title == "Team wiki"
