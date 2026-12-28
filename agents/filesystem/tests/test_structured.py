"""Structured (JSON/XML/HTML) parser tests.

All fixtures are synthetic: never copied from real documents and never
containing a real secret.

The flattened text carries a few labels ("connected to", "receives from",
"[title]", "(part N)"); they are part of the indexed-text format, so the
assertions below use them verbatim.
"""

import json

import pytest

from polder_agent_filesystem.config import ParserExtensionConfig, ParsersConfig
from polder_agent_filesystem.processor.parser_registry import (
    EmptyContentError,
    ParseError,
    extract_text,
)
from polder_agent_filesystem.processor.structured import detect_shape, emit


@pytest.fixture
def parsers() -> ParsersConfig:
    common = dict(
        block_max_chars=900, max_depth=20, max_records=5000, max_value_chars=400, max_bytes_mb=20
    )
    return ParsersConfig(
        extensions={
            "json": ParserExtensionConfig(enabled=True, **common),
            "xml": ParserExtensionConfig(enabled=True, **common),
            "xsl": ParserExtensionConfig(enabled=True, **common),
            "html": ParserExtensionConfig(enabled=True, **common),
            "htm": ParserExtensionConfig(enabled=True, **common),
        }
    )


NODERED_FLOW = [
    {"id": "tab1", "type": "tab", "label": "Main flow"},
    {
        "id": "a1",
        "type": "mqtt in",
        "z": "tab1",
        "name": "Line 2 status",
        "topic": "factory/line2/status",
        "x": 100,
        "y": 200,
        "wires": [["b2"]],
    },
    {
        "id": "b2",
        "type": "influxdb out",
        "z": "tab1",
        "name": "Metrics store",
        "measurement": "line_status",
        "x": 300,
        "y": 200,
        "wires": [],
    },
]


def test_nodered_resolves_wires_to_target_names(tmp_path, parsers):
    """The whole point: 'MQTT' and 'InfluxDB' must land in one block."""
    f = tmp_path / "flows.json"
    f.write_text(json.dumps(NODERED_FLOW), encoding="utf-8")
    text = extract_text(str(f), "json", parsers)

    assert "[flow overview — 2 nodes]" in text
    assert '[node 1 of 2 — tab "Main flow": mqtt in "Line 2 status"]' in text
    assert 'connected to: influxdb out "Metrics store"' in text
    assert 'receives from: mqtt in "Line 2 status"' in text
    assert "factory/line2/status" in text
    # Opaque graph bookkeeping must not be embedded as if it meant something.
    assert "wires" not in text
    assert '"b2"' not in text


def test_nodered_shape_detected_from_structure_not_filename(tmp_path, parsers):
    assert detect_shape(NODERED_FLOW) == "node-red"
    assert detect_shape({"openapi": "3.0.0", "paths": {}}) == "openapi"
    assert detect_shape({"arbitrary": 1}) == "generic"
    assert detect_shape([1, 2, 3]) == "generic"


def test_openapi_emits_one_block_per_operation(tmp_path, parsers):
    api = {
        "openapi": "3.0.0",
        "info": {"title": "Orders API", "version": "1.2"},
        "paths": {
            "/orders": {"get": {"summary": "List orders", "operationId": "listOrders"}},
            "/orders/{id}": {
                "delete": {
                    "summary": "Delete order",
                    "parameters": [{"name": "id", "in": "path", "required": True}],
                }
            },
        },
    }
    f = tmp_path / "openapi.json"
    f.write_text(json.dumps(api), encoding="utf-8")
    text = extract_text(str(f), "json", parsers)
    assert "[api overview]" in text
    assert "[GET /orders]" in text
    assert "[DELETE /orders/{id}]" in text
    assert "parameter id (path) required" in text
    assert "List orders" in text


def test_continuation_blocks_are_numbered_as_parts(parsers):
    """An over-long block continues under '<title> (part N)'; the default title is 'contents'."""
    cfg = parsers.extensions["json"]
    text = emit({f"key{i}": "v" * 50 for i in range(20)}, cfg)
    assert text.startswith("[contents]\n")
    assert "[contents (part 2)]" in text


def test_blocks_stay_under_block_max_chars(tmp_path, parsers):
    """IndexManager truncates a paragraph at chunk_max_chars — an over-long
    block would silently lose its tail, so packing is a hard contract."""
    big = [
        {"id": f"n{i}", "type": "function", "wires": [], "name": f"node {i}", "func": "x" * 300}
        for i in range(40)
    ]
    big.insert(0, {"id": "t", "type": "tab", "label": "T"})
    f = tmp_path / "big.json"
    f.write_text(json.dumps(big), encoding="utf-8")
    text = extract_text(str(f), "json", parsers)

    cap = parsers.extensions["json"].block_max_chars
    for block in text.split("\n\n"):
        assert len(block) <= cap + 200, f"block of {len(block)} chars exceeds {cap}"


def test_json_leaf_values_survive_the_walk(tmp_path, parsers):
    """Round-trip: every leaf that goes in must come out."""
    data = {
        "system": "Gateway",
        "port": 1337,
        "active": True,
        "tags": ["billing", "reports"],
        "nested": {"deep": "value"},
    }
    f = tmp_path / "cfg.json"
    f.write_text(json.dumps(data), encoding="utf-8")
    text = extract_text(str(f), "json", parsers)
    for leaf in ["Gateway", "1337", "true", "billing", "reports", "value"]:
        assert leaf in text, f"leaf {leaf!r} lost in flattening"


def test_jsonl_fallback(tmp_path, parsers):
    f = tmp_path / "log.json"
    f.write_text('{"a": "first"}\n{"a": "second"}\n', encoding="utf-8")
    text = extract_text(str(f), "json", parsers)
    assert "first" in text
    assert "second" in text


def test_json_sniffing_rejects_renamed_file(tmp_path, parsers):
    f = tmp_path / "fake.json"
    f.write_bytes(b"%PDF-1.4 this is not json")
    with pytest.raises(ParseError, match="not JSON"):
        extract_text(str(f), "json", parsers)


def test_xml_attributes_and_repeated_siblings(tmp_path, parsers):
    f = tmp_path / "opc.xml"
    f.write_text(
        '<?xml version="1.0"?><OpcConfig line="Line8">'
        '<Tag name="Temperature" unit="C"/>'
        '<Tag name="Speed" unit="m/s"/></OpcConfig>',
        encoding="utf-8",
    )
    text = extract_text(str(f), "xml", parsers)
    assert "Line8" in text
    assert "Temperature" in text
    assert "Speed" in text
    assert "Tag[0]" in text  # repeated siblings -> list
    assert "Tag[1]" in text


def test_xsl_uses_the_xml_parser(tmp_path, parsers):
    f = tmp_path / "transform.xsl"
    f.write_text(
        '<?xml version="1.0"?><stylesheet version="1.0">'
        '<template match="/"><value-of select="invoicenumber"/></template>'
        "</stylesheet>",
        encoding="utf-8",
    )
    text = extract_text(str(f), "xsl", parsers)
    assert "invoicenumber" in text


def test_connection_manager_export_is_refused_as_empty_not_as_error(tmp_path, parsers):
    """A deliberate refusal must not hide among genuine parse failures."""
    f = tmp_path / "connections.xml"
    f.write_text(
        '<?xml version="1.0"?>'
        '<Connections Name="Infra" ConfVersion="2.6" EncryptionEngine="AES">'
        '<Node Name="srv" Hostname="192.0.2.10" Username="u" Password="x"/>'
        "</Connections>",
        encoding="utf-8",
    )
    with pytest.raises(EmptyContentError):
        extract_text(str(f), "xml", parsers)


def test_billion_laughs_is_rejected_not_a_memory_error(tmp_path, parsers):
    f = tmp_path / "bom.xml"
    f.write_text(
        '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
        '<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
        '<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">]>'
        "<lolz>&lol3;</lolz>",
        encoding="utf-8",
    )
    with pytest.raises(ParseError, match="unsafe XML"):
        extract_text(str(f), "xml", parsers)


def test_xml_over_byte_cap_is_rejected(tmp_path, parsers):
    parsers.extensions["xml"].max_bytes_mb = 1
    f = tmp_path / "dump.xml"
    f.write_text("<root>" + ("<r>x</r>" * 200_000) + "</root>", encoding="utf-8")
    with pytest.raises(ParseError, match="max_bytes_mb"):
        extract_text(str(f), "xml", parsers)


def test_html_keeps_title_and_headings_drops_script(tmp_path, parsers):
    f = tmp_path / "install.html"
    f.write_text(
        "<html><head><title>Gateway installation</title>"
        "<style>p{color:red}</style></head><body>"
        "<h1>Gateway installation v3</h1>"
        "<p>Start the AS2 service on port 4080.</p>"
        "<script>alert('xss')</script></body></html>",
        encoding="utf-8",
    )
    text = extract_text(str(f), "html", parsers)
    assert "[title] Gateway installation" in text
    assert "[h1] Gateway installation v3" in text
    assert "port 4080" in text
    assert "alert" not in text  # script stripped
    assert "color:red" not in text  # style stripped


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<head><title>Price list</title></head>", "[title] Price list"),
        ("<title>Price list</title>Grain<br>14.00", "[title] Price list\n\nGrain 14.00"),
        (
            "<html><head><title>Price list</title></head><body><div>Grain</div></body></html>",
            "[title] Price list\n\nGrain",
        ),
        ("<title>Price list</title><p>Grain</p>", "[title] Price list\nGrain"),
    ],
    ids=["title only", "loose text", "div", "paragraph"],
)
def test_a_title_does_not_stand_in_for_the_text_of_the_page(tmp_path, parsers, html, expected):
    f = tmp_path / "prices.html"
    f.write_text(html, encoding="utf-8")
    assert extract_text(str(f), "html", parsers) == expected


def test_html_cp1252_without_bom_decodes(tmp_path, parsers):
    f = tmp_path / "legacy.htm"
    f.write_bytes("<html><body><p>Caf\xe9 menu</p></body></html>".encode("cp1252"))
    text = extract_text(str(f), "htm", parsers)
    assert "Café" in text


def test_empty_json_object_raises_empty_content(tmp_path, parsers):
    f = tmp_path / "empty.json"
    f.write_text("{}", encoding="utf-8")
    with pytest.raises(EmptyContentError):
        extract_text(str(f), "json", parsers)
