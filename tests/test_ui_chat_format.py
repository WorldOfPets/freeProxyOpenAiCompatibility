"""Inline markdown formatting for assistant replies in the UI chat.

The parser is plain JavaScript in ``static/ui/chat-format.js``. These tests run
it under Node when available (no browser) and also check the source wiring:
the script is loaded before ``app.js`` and ``renderChatText()`` never uses
HTML string APIs.
"""

from __future__ import annotations

import importlib.resources
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

NODE = shutil.which("node")
ROOT = Path(__file__).resolve().parents[1]
CHAT_FORMAT = ROOT / "src" / "freeproxy" / "static" / "ui" / "chat-format.js"
BASE_TEMPLATE = ROOT / "src" / "freeproxy" / "templates" / "ui" / "base.html"
PLAYGROUND_TEMPLATE = ROOT / "src" / "freeproxy" / "templates" / "ui" / "playground.html"
APP_JS = ROOT / "src" / "freeproxy" / "static" / "ui" / "app.js"
APP_CSS = ROOT / "src" / "freeproxy" / "static" / "ui" / "app.css"

requires_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _run_node(script: str) -> Any:
    assert NODE is not None
    result = subprocess.run(
        [NODE, "-e", script, str(CHAT_FORMAT)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    return json.loads(result.stdout)


def _text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


def _strong(*children: dict[str, Any]) -> dict[str, Any]:
    return {"type": "strong", "children": list(children)}


def _em(*children: dict[str, Any]) -> dict[str, Any]:
    return {"type": "em", "children": list(children)}


@requires_node
def test_parse_inline_supports_emphasis_nesting_and_escapes() -> None:
    cases = {
        "**bold**": [_strong(_text("bold"))],
        "__bold__": [_strong(_text("bold"))],
        "*italic*": [_em(_text("italic"))],
        "_italic_": [_em(_text("italic"))],
        "***both***": [_strong(_em(_text("both")))],
        "**bold *italic***": [_strong(_text("bold "), _em(_text("italic")))],
        "*italic **bold***": [_em(_text("italic "), _strong(_text("bold")))],
        "**bold _italic_**": [_strong(_text("bold "), _em(_text("italic")))],
        "x __bold__ y": [_text("x "), _strong(_text("bold")), _text(" y")],
        "**b** and *i*": [_strong(_text("b")), _text(" and "), _em(_text("i"))],
        "line1\nline2 **b** a  b": [
            _text("line1\nline2 "),
            _strong(_text("b")),
            _text(" a  b"),
        ],
        r"\*not italic\*": [_text("*not italic*")],
        r"\*\*literal\*\*": [_text("**literal**")],
        r"\_not italic\_": [_text("_not italic_")],
        "snake_case_name": [_text("snake_case_name")],
        "foo__bar__baz": [_text("foo__bar__baz")],
        "**unclosed": [_text("**unclosed")],
        "*unclosed": [_text("*unclosed")],
        "** **": [_text("** **")],
        "<script>alert(1)</script>": [_text("<script>alert(1)</script>")],
    }
    script = (
        "const format = require(process.argv[1]);"
        "const cases = JSON.parse(process.argv[2]);"
        "const out = {};"
        "for (const source of cases) out[source] = format.parseInline(source);"
        "process.stdout.write(JSON.stringify(out));"
    )
    # Pass cases through the script body to avoid OS argument limits.
    script = script.replace("JSON.parse(process.argv[2])", json.dumps(list(cases)))
    actual = _run_node(script)
    for source, expected in cases.items():
        assert actual[source] == expected, source


@requires_node
def test_render_chat_text_builds_safe_dom_nodes() -> None:
    script = """
const format = require(process.argv[1]);
class FakeNode {
  constructor(kind, value) { this.kind = kind; this.value = value; this.children = []; }
  appendChild(child) { this.children.push(child); return child; }
}
const document = {
  createTextNode: (text) => new FakeNode("text", text),
  createElement: (tag) => new FakeNode("element", tag),
  createDocumentFragment: () => new FakeNode("fragment", "#fragment"),
};
function serialize(node) {
  if (node.kind === "text") return { kind: "text", text: node.value };
  const out = { kind: node.kind, children: node.children.map(serialize) };
  if (node.kind === "element") out.tag = node.value;
  return out;
}
function makeContainer() {
  return {
    ownerDocument: document,
    textContent: "",
    children: [],
    replaceChildren(fragment) { this.children = [fragment]; },
  };
}
const container = makeContainer();
format.renderChatText(container, "**bold** and <img src=x> *it*");
const plain = makeContainer();
plain.children = [];
let created = 0;
const countingDocument = {
  createTextNode: (text) => { created += 1; return { kind: "text", value: text }; },
  createElement: (tag) => { created += 1; return { kind: "element", value: tag, children: [] }; },
  createDocumentFragment: () => { created += 1; return { kind: "fragment", children: [] }; },
};
plain.ownerDocument = countingDocument;
format.renderChatText(plain, "**raw** <b>", { markdown: false });
format.renderChatText(null, "ignored");
process.stdout.write(JSON.stringify({
  tree: serialize(container.children[0]),
  plainText: plain.textContent,
  plainChildren: plain.children.length,
  plainCreated: created,
}));
"""
    result = _run_node(script)
    assert result["tree"] == {
        "kind": "fragment",
        "children": [
            {
                "kind": "element",
                "tag": "strong",
                "children": [{"kind": "text", "text": "bold"}],
            },
            {"kind": "text", "text": " and <img src=x> "},
            {
                "kind": "element",
                "tag": "em",
                "children": [{"kind": "text", "text": "it"}],
            },
        ],
    }
    assert result["plainText"] == "**raw** <b>"
    assert result["plainChildren"] == 0
    assert result["plainCreated"] == 0


@requires_node
def test_hostile_markup_terminates_and_preserves_text() -> None:
    script = """
const format = require(process.argv[1]);
class FakeNode {
  constructor(kind, value) { this.kind = kind; this.value = value; this.children = []; }
  appendChild(child) { this.children.push(child); return child; }
}
const document = {
  createTextNode: (text) => new FakeNode("text", text),
  createElement: (tag) => new FakeNode("element", tag),
  createDocumentFragment: () => new FakeNode("fragment", "#fragment"),
};
function makeContainer() {
  return {
    ownerDocument: document,
    textContent: "",
    children: [],
    replaceChildren(fragment) { this.children = [fragment]; },
  };
}
function plain(tokens) {
  let out = "";
  for (const token of tokens) {
    if (token.type === "text") out += token.text;
    else out += plain(token.children || []);
  }
  return out;
}
function tokenStats(tokens, depth = 0) {
  const stats = { count: 0, safe: true, maxDepth: depth };
  for (const token of tokens) {
    stats.count += 1;
    if (token.type === "text") continue;
    if (token.type !== "strong" && token.type !== "em") {
      stats.safe = false;
      continue;
    }
    const nested = tokenStats(token.children || [], depth + 1);
    stats.count += nested.count;
    stats.safe = stats.safe && nested.safe;
    stats.maxDepth = Math.max(stats.maxDepth, nested.maxDepth);
  }
  return stats;
}
function nodeText(node) {
  if (node.kind === "text") return node.value;
  return node.children.map(nodeText).join("");
}
function nodeTags(node, tags = new Set()) {
  if (node.kind === "element") tags.add(node.value);
  for (const child of node.children || []) nodeTags(child, tags);
  return tags;
}
function measure(source) {
  const parseStart = performance.now();
  const tokens = format.parseInline(source);
  const parseMs = performance.now() - parseStart;
  const stats = tokenStats(tokens);
  const parsed = plain(tokens);
  const container = makeContainer();
  const renderStart = performance.now();
  format.renderChatText(container, source);
  const renderMs = performance.now() - renderStart;
  const root = container.children[0];
  const tags = Array.from(nodeTags(root));
  return {
    length: source.length,
    parseMs,
    renderMs,
    plainPreserved: parsed === source,
    renderPreserved: nodeText(root) === source,
    tokens: stats.count,
    maxDepth: stats.maxDepth,
    safeTypes: stats.safe,
    safeTags: tags.every((tag) => tag === "strong" || tag === "em"),
  };
}
const cases = {
  repeatedEm: "*a ".repeat(11000),
  repeatedStrong: "**a ".repeat(8000),
  mixedDeep: "*a _b ".repeat(6000),
  deepStars: "*".repeat(1000) + "x" + "*".repeat(1000),
  deepStrongMarkers: "**".repeat(500) + "x" + "**".repeat(500),
};
const out = {};
for (const [name, source] of Object.entries(cases)) out[name] = measure(source);
process.stdout.write(JSON.stringify(out));
"""
    results = _run_node(script)
    for name, result in results.items():
        assert result["plainPreserved"] is True, name
        assert result["renderPreserved"] is True, name
        assert result["safeTypes"] is True, name
        assert result["safeTags"] is True, name
        assert result["length"] >= 2000, (name, result["length"])
        # Budgeting should keep hostile input in the low milliseconds; allow
        # plenty of headroom for slow CI runners while still failing hangs.
        assert result["parseMs"] < 2000, (name, result["parseMs"])
        assert result["renderMs"] < 2000, (name, result["renderMs"])


def test_chat_format_script_never_uses_html_string_sinks() -> None:
    source = CHAT_FORMAT.read_text(encoding="utf-8")
    assert "innerHTML" not in source
    assert "outerHTML" not in source
    assert "insertAdjacentHTML" not in source
    assert "document.write" not in source
    assert "MAX_DEPTH" in source
    assert "WORK_PER_CHAR" in source
    render = source[source.index("function renderChatText(") : source.index("const api =")]
    assert "createTextNode" in source
    assert "createElement" in source
    assert "replaceChildren" in render
    assert "textContent = value" in render


def test_base_loads_chat_format_before_app_and_app_formats_assistant() -> None:
    base = BASE_TEMPLATE.read_text(encoding="utf-8")
    chat_tag = '<script src="/ui/static/chat-format.js" defer></script>'
    app_tag = '<script src="/ui/static/app.js" defer></script>'
    assert chat_tag in base
    assert app_tag in base
    assert base.index(chat_tag) < base.index(app_tag)

    script = APP_JS.read_text(encoding="utf-8")
    assert "window.FreeProxyChatFormat" in script
    assert "renderChatText" in script
    create = script[
        script.index("function createTurn(") : script.index("function ensureAssistantTurn(")
    ]
    assert "function renderAssistantText(" in script
    assert 'if (role === "assistant")' in create
    assert "renderAssistantText(text, content)" in create
    assert "text.textContent = content;" in create
    append = script[
        script.index("function appendAssistant(") : script.index("function clearReasoning(")
    ]
    # Raw markdown stays in turn.content (history, copy, storage) and the whole
    # bubble is re-rendered on each delta so split markers collapse correctly.
    assert "turn.content += content;" in append
    assert "renderAssistantText(turn.text, turn.content);" in append
    assert "turn.text.append(" not in append


def test_navigation_marks_chat_first_and_highlights_it() -> None:
    base = BASE_TEMPLATE.read_text(encoding="utf-8")
    nav_items = base[base.index("{% set nav_items = [") : base.index("] %}")]
    assert nav_items.index('"key": "playground"') < nav_items.index('"key": "dashboard"')
    assert '{"key": "playground", "href": "/ui/playground", "label": "Чат", "primary": true}' in (
        nav_items
    )
    assert "nav__link nav__link--chat" in base
    assert '{{ icon("chat", 16) }}' in base
    assert 'aria-current="page"' in base

    playground = PLAYGROUND_TEMPLATE.read_text(encoding="utf-8")
    assert "{% block title %}Чат — FreeProxyAPI{% endblock %}" in playground
    assert "<h1>Чат</h1>" in playground
    assert "Чат требует JavaScript" in playground

    css = APP_CSS.read_text(encoding="utf-8")
    chat_link = css[css.index(".nav__link--chat {") : css.index(".topbar__side {")]
    assert "background: var(--accent);" in chat_link
    assert "color: var(--accent-ink);" in chat_link
    assert ".nav__link--chat:hover" in chat_link
    assert '.nav__link--chat[aria-current="page"]' in chat_link
    assert ".nav__link--chat:focus-visible" in chat_link
    text_rules = css[css.index(".chat-turn__text {") :]
    assert ".chat-turn__text strong" in text_rules
    assert ".chat-turn__text em" in text_rules


def test_packaged_chat_format_asset_exists() -> None:
    resource = importlib.resources.files("freeproxy") / "static" / "ui" / "chat-format.js"
    assert resource.is_file()
    assert "FreeProxyChatFormat" in resource.read_text(encoding="utf-8")
