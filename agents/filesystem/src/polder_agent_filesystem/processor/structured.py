"""Structure-aware flattening of JSON/XML trees into retrievable plain text.

Why this exists: chunking raw JSON/XML at character boundaries splits objects
mid-brace and embeds punctuation and opaque ids as if they were meaning. A
node-red flow stores its graph as ``"wires":[["b7c1f2"]]`` — the words a human
would search for ("MQTT", "InfluxDB") never appear next to each other, so the
vector cannot answer "how does the MQTT flow reach InfluxDB?".

The output is deliberately a *mechanical transliteration*, not a summary: every
value is copied byte-for-byte from the source, so a cited block is literally
true, while reading like prose rather than like code. No LLM is involved.

Both formats are normalized to the same node model (``dict | list | scalar``)
so one walk serves both:
- XML attributes become ``@name`` keys, element text becomes ``#text``, and
  repeated sibling tags collapse into a list.
- JSON is already in the model.

Emitted text is packed into blocks separated by a blank line, because
IndexManager chunks on ``\\n\\n`` boundaries (one chunk per paragraph).
"""

import json
import logging
import re
from typing import Any

from polder_agent_filesystem.config import ParserExtensionConfig, RedactionConfig
from polder_agent_filesystem.processor.redaction import redact_value

logger = logging.getLogger("filesystem.parser")

# The labels emitted below ("flow overview", "connected to", "receives from",
# "api overview", "required", "(part N)", ...) land in the indexed text, so
# renaming them is a parser-output change that needs a PARSER_VERSIONS bump.

# Node-red bookkeeping that carries no meaning for retrieval.
_NODERED_DROP = frozenset({"id", "z", "x", "y", "wires", "g", "_order"})

_NS_RE = re.compile(r"^\{[^}]*\}")


def _local(tag: str) -> str:
    """Strip an XML namespace: '{http://...}Connections' -> 'Connections'."""
    return _NS_RE.sub("", tag)


def element_to_node(elem, cfg: ParserExtensionConfig, depth: int = 0) -> Any:
    """Convert an ElementTree element into the normalized node model."""
    if depth >= cfg.max_depth:
        return "..."

    node: dict[str, Any] = {}
    for k, v in elem.attrib.items():
        node["@" + _local(k)] = v

    children = list(elem)
    if children:
        grouped: dict[str, list] = {}
        for child in children[: cfg.max_records]:
            grouped.setdefault(_local(child.tag), []).append(element_to_node(child, cfg, depth + 1))
        for tag, items in grouped.items():
            node[tag] = items[0] if len(items) == 1 else items

    text = (elem.text or "").strip()
    if text:
        if not node:
            return text
        node["#text"] = text

    return node or ""


# --- Shape detection --------------------------------------------------------


def detect_shape(data: Any) -> str:
    """Identify a well-known document shape from STRUCTURE, never the filename.

    Returns one of: "node-red", "openapi", "generic".
    """
    if isinstance(data, list) and data:
        objs = [x for x in data if isinstance(x, dict)]
        if objs and len(objs) >= len(data) // 2:
            typed = sum(1 for o in objs if "id" in o and "type" in o)
            if typed >= max(1, len(objs) // 2) and any("wires" in o for o in objs):
                return "node-red"
    if (
        isinstance(data, dict)
        and ("openapi" in data or "swagger" in data)
        and isinstance(data.get("paths"), dict)
    ):
        return "openapi"
    return "generic"


# --- Block packing ----------------------------------------------------------


def _pack(header: str, lines: list[str], cfg: ParserExtensionConfig) -> list[str]:
    """Pack lines into blocks under block_max_chars, each carrying the header.

    Continuation blocks get a '(part N)' suffix rather than dropping the tail —
    IndexManager truncates a paragraph at chunk_max_chars, so an over-long block
    would silently lose its end.
    """
    blocks: list[str] = []
    cur: list[str] = []
    size = 0
    part = 1

    def flush() -> None:
        nonlocal cur, size, part
        if not cur:
            return
        h = header if part == 1 else f"{header} (part {part})"
        blocks.append(f"[{h}]\n" + "\n".join(cur))
        cur = []
        size = 0
        part += 1

    budget = max(200, cfg.block_max_chars - len(header) - 4)
    for ln in lines:
        if size + len(ln) + 1 > budget and cur:
            flush()
        cur.append(ln)
        size += len(ln) + 1
    flush()
    return blocks


def _scalar(
    v: Any, cfg: ParserExtensionConfig, key: str = "", redaction: RedactionConfig | None = None
) -> str:
    """Render one value, redacting it when its KEY names a credential.

    This is the strongest redaction available anywhere in the pipeline: the
    decision is made from the key alone, while the structure still exists, so
    an opaque or base64 value is treated exactly like a plaintext one. Every
    other parser has lost the key by the time its text reaches the choke point.
    """
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return ""
    s = str(v)
    s = " ".join(s.split())
    if redaction is not None and key:
        s, hit = redact_value(key, s, redaction)
        if hit:
            return s
    if len(s) > cfg.max_value_chars:
        s = s[: cfg.max_value_chars] + "…"
    return s


# --- Emitters ---------------------------------------------------------------


def _emit_nodered(
    data: list, cfg: ParserExtensionConfig, redaction: RedactionConfig | None = None
) -> list[str]:
    """One block per node, with wires resolved to the TARGET NODE'S NAME.

    Resolving the graph is the whole point: it puts the nouns a person would
    search for ('mqtt in', 'influxdb out') inside one block, and lets a reader
    follow a hop without opening the file.
    """
    by_id: dict[str, dict] = {n["id"]: n for n in data if isinstance(n, dict) and "id" in n}

    def label(nid: str) -> str:
        n = by_id.get(nid)
        if not n:
            return f"unknown node {nid}"
        name = n.get("name") or ""
        t = n.get("type", "?")
        return f'{t} "{name}"' if name else t

    tabs = {n["id"]: (n.get("label") or "") for n in by_id.values() if n.get("type") == "tab"}

    # Reverse edges so every block states both directions and stands alone.
    incoming: dict[str, list[str]] = {}
    for n in by_id.values():
        for port in n.get("wires") or []:
            for target in port or []:
                incoming.setdefault(target, []).append(n["id"])

    nodes = [n for n in by_id.values() if n.get("type") != "tab"]
    blocks: list[str] = []

    header_lines = []
    tab_names = [v for v in tabs.values() if v]
    if tab_names:
        header_lines.append("tabs = " + ", ".join(tab_names))
    type_counts: dict[str, int] = {}
    for n in by_id.values():
        type_counts[n.get("type", "?")] = type_counts.get(n.get("type", "?"), 0) + 1
    header_lines.append(
        "type counts = "
        + ", ".join(f"{t}:{c}" for t, c in sorted(type_counts.items(), key=lambda x: -x[1]))
    )
    blocks += _pack(f"flow overview — {len(nodes)} nodes", header_lines, cfg)

    for i, n in enumerate(nodes[: cfg.max_records], start=1):
        name = n.get("name") or ""
        ntype = n.get("type", "?")
        tab = tabs.get(n.get("z", ""), "")
        title = f"node {i} of {len(nodes)}"
        if tab:
            title += f' — tab "{tab}"'
        title += f": {ntype}" + (f' "{name}"' if name else "")

        lines = [f"type = {ntype}"]
        if name:
            lines.append(f"name = {name}")
        for k, v in n.items():
            if k in _NODERED_DROP or k in ("type", "name"):
                continue
            if isinstance(v, (dict, list)):
                v = json.dumps(v, ensure_ascii=False)
            s = _scalar(v, cfg, k, redaction)
            if s:
                lines.append(f"{k} = {s}")

        outs = [t for port in (n.get("wires") or []) for t in (port or [])]
        if outs:
            lines.append("connected to: " + ", ".join(label(t) for t in outs))
        ins = incoming.get(n["id"], [])
        if ins:
            lines.append("receives from: " + ", ".join(label(s) for s in ins))

        blocks += _pack(title, lines, cfg)
    return blocks


def _emit_openapi(
    data: dict, cfg: ParserExtensionConfig, redaction: RedactionConfig | None = None
) -> list[str]:
    """One block per OPERATION — the unit a person actually asks about."""
    blocks: list[str] = []
    info = data.get("info") or {}
    head = []
    if info.get("title"):
        head.append(f"title = {_scalar(info['title'], cfg)}")
    if info.get("version"):
        head.append(f"version = {_scalar(info['version'], cfg)}")
    if info.get("description"):
        head.append(f"description = {_scalar(info['description'], cfg)}")
    for s in (data.get("servers") or [])[:5]:
        if isinstance(s, dict) and s.get("url"):
            head.append(f"server = {_scalar(s['url'], cfg)}")
    paths = data.get("paths") or {}
    head.append(f"paths = {len(paths)}")
    blocks += _pack("api overview", head, cfg)

    n = 0
    for path, ops in paths.items():
        if not isinstance(ops, dict):
            continue
        for method, op in ops.items():
            if not isinstance(op, dict):
                continue
            n += 1
            if n > cfg.max_records:
                return blocks
            lines = []
            if op.get("summary"):
                lines.append(f"summary = {_scalar(op['summary'], cfg)}")
            if op.get("description"):
                lines.append(f"description = {_scalar(op['description'], cfg)}")
            if op.get("operationId"):
                lines.append(f"operationId = {_scalar(op['operationId'], cfg)}")
            if op.get("tags"):
                lines.append("tags = " + ", ".join(str(t) for t in op["tags"]))
            for p in (op.get("parameters") or [])[:20]:
                if isinstance(p, dict):
                    lines.append(
                        f"parameter {p.get('name', '?')} ({p.get('in', '?')})"
                        + (" required" if p.get("required") else "")
                    )
            for code, resp in (op.get("responses") or {}).items():
                d = resp.get("description", "") if isinstance(resp, dict) else ""
                lines.append(f"response {code} = {_scalar(d, cfg)}")
            blocks += _pack(f"{method.upper()} {path}", lines, cfg)
    return blocks


def _walk_leaves(
    node: Any,
    cfg: ParserExtensionConfig,
    path: str = "",
    depth: int = 0,
    out: list[str] | None = None,
    key: str = "",
    redaction: RedactionConfig | None = None,
) -> list[str]:
    if out is None:
        out = []
    if len(out) >= cfg.max_records or depth >= cfg.max_depth:
        return out
    if isinstance(node, dict):
        for k, v in node.items():
            key = _local(str(k))
            child = f"{path}.{key}" if path else key
            _walk_leaves(v, cfg, child, depth + 1, out, key, redaction)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            if len(out) >= cfg.max_records:
                break
            _walk_leaves(v, cfg, f"{path}[{i}]", depth + 1, out, key, redaction)
    else:
        s = _scalar(node, cfg, key, redaction)
        if s:
            out.append(f"{path} = {s}" if path else s)
    return out


def _emit_generic(
    data: Any, cfg: ParserExtensionConfig, title: str, redaction: RedactionConfig | None = None
) -> list[str]:
    return _pack(title, _walk_leaves(data, cfg, redaction=redaction), cfg)


def emit(
    data: Any,
    cfg: ParserExtensionConfig,
    title: str = "contents",
    redaction: RedactionConfig | None = None,
) -> str:
    """Flatten a normalized node tree into blocks of retrievable text."""
    shape = detect_shape(data)
    if shape == "node-red":
        blocks = _emit_nodered(data, cfg, redaction)
    elif shape == "openapi":
        blocks = _emit_openapi(data, cfg, redaction)
    else:
        blocks = _emit_generic(data, cfg, title, redaction)
    return "\n\n".join(b for b in blocks if b.strip())
