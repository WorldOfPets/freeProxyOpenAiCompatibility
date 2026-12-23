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
    script = script.replace(
        "const format = require(process.argv[1]);",
        "import { pathToFileURL } from 'node:url';\n"
        "const format = (await import(pathToFileURL(process.argv[1]).href)).default;",
    )
    result = subprocess.run(
        [NODE, "--input-type=module", "-e", script, str(CHAT_FORMAT)],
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


@requires_node
def test_unclosed_fence_keeps_inline_markers_literal_and_stays_fast() -> None:
    script = """
const format = require(process.argv[1]);
class FakeNode {
  constructor(kind, value) { this.kind = kind; this.value = value; this.children = []; this.className = ""; this.textContent = ""; }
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
function nodeText(node) {
  if (node.kind === "text") return node.value;
  if (node.kind === "element" && node.value === "code") return node.textContent;
  return node.children.map(nodeText).join("");
}
function nodeTags(node, tags = new Set()) {
  if (node.kind === "element") tags.add(node.value);
  for (const child of node.children || []) nodeTags(child, tags);
  return tags;
}
const unclosedSource = "```js\\n**bold** and *it*";
const unclosed = makeContainer();
format.renderMarkdown(unclosed, unclosedSource);
const closed = makeContainer();
format.renderMarkdown(closed, "```js\\n**bold** and *it*\\n```\\n**inline** *em*");
const inline = makeContainer();
format.renderMarkdown(inline, "**bold** and *it*");
const manySource = "``` **bold** *it*\\n".repeat(20000);
const many = makeContainer();
const start = performance.now();
format.renderMarkdown(many, manySource);
const elapsedMs = performance.now() - start;
process.stdout.write(JSON.stringify({
  unclosedTags: Array.from(nodeTags(unclosed.children[0])),
  unclosedText: nodeText(unclosed.children[0]),
  closedTags: Array.from(nodeTags(closed.children[0])),
  closedText: nodeText(closed.children[0]),
  closedPre: JSON.stringify(closed.children[0].children.find((child) => child.value === "pre") || null),
  inlineTags: Array.from(nodeTags(inline.children[0])),
  inlineText: nodeText(inline.children[0]),
  manyTags: Array.from(nodeTags(many.children[0])),
  manyPreserved: nodeText(many.children[0]) === manySource,
  manyElapsedMs: elapsedMs,
}));
"""
    result = _run_node(script)
    assert "strong" not in result["unclosedTags"]
    assert "em" not in result["unclosedTags"]
    assert "pre" not in result["unclosedTags"]
    assert "code" not in result["unclosedTags"]
    assert result["unclosedText"] == "```js\n**bold** and *it*"

    assert {"pre", "code", "strong", "em"} <= set(result["closedTags"])
    assert result["closedText"] == "**bold** and *it*inline em"
    assert result["closedPre"] is not None
    assert '"textContent":"**bold** and *it*"' in result["closedPre"]

    assert set(result["inlineTags"]) == {"strong", "em"}
    assert result["inlineText"] == "bold and it"

    assert result["manyTags"] == []
    assert result["manyPreserved"] is True
    assert result["manyElapsedMs"] < 500, result["manyElapsedMs"]


@requires_node
def test_render_markdown_renders_fences_and_keeps_unclosed_fence_literal() -> None:
    script = """
const format = require(process.argv[1]);
class FakeNode {
  constructor(kind, value) { this.kind = kind; this.value = value; this.children = []; this.className = ""; this.textContent = ""; }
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
function serialize(node) {
  if (node.kind === "text") return { kind: "text", text: node.value };
  const out = { kind: node.kind, children: node.children.map(serialize) };
  if (node.kind === "element") { out.tag = node.value; out.className = node.className; out.textContent = node.textContent; }
  return out;
}
function nodeText(node) {
  if (node.kind === "text") return node.value;
  if (node.kind === "element" && node.value === "code") return node.textContent;
  return node.children.map(nodeText).join("");
}
function nodeTags(node, tags = new Set()) {
  if (node.kind === "element") tags.add(node.value);
  for (const child of node.children || []) nodeTags(child, tags);
  return tags;
}
const fenced = makeContainer();
format.renderMarkdown(fenced, "before **bold** *it*\\n```js\\n<b>hi</b>\\n```\\nafter <script>x</script>");
const unclosed = makeContainer();
format.renderMarkdown(unclosed, "```js\\nconst x = 1");
const plain = makeContainer();
format.renderMarkdown(plain, "**bold** and *it*");
process.stdout.write(JSON.stringify({
  fenced: serialize(fenced.children[0]),
  fencedText: nodeText(fenced.children[0]),
  fencedTags: Array.from(nodeTags(fenced.children[0])),
  unclosed: serialize(unclosed.children[0]),
  unclosedText: nodeText(unclosed.children[0]),
  unclosedTags: Array.from(nodeTags(unclosed.children[0])),
  plainTags: Array.from(nodeTags(plain.children[0])),
}));
"""
    result = _run_node(script)
    assert set(result["fencedTags"]) == {"strong", "em", "pre", "code"}
    assert result["fencedText"] == "before bold it<b>hi</b>after <script>x</script>"
    pre = next(child for child in result["fenced"]["children"] if child.get("tag") == "pre")
    assert pre["className"] == "code-block"
    assert pre["children"][0]["tag"] == "code"
    assert pre["children"][0]["textContent"] == "<b>hi</b>"
    # An unclosed fence stays literal text: no pre/code node is created.
    assert "pre" not in result["unclosedTags"]
    assert "code" not in result["unclosedTags"]
    assert result["unclosedText"] == "```js\nconst x = 1"
    assert set(result["plainTags"]) <= {"fragment", "strong", "em"}
    assert "script" not in result["fencedTags"]
    assert "img" not in result["fencedTags"]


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


def test_base_loads_app_module_and_chat_uses_es_chat_format() -> None:
    base = BASE_TEMPLATE.read_text(encoding="utf-8")
    app_tag = '<script type="module" src="/ui/static/app.js"></script>'
    assert app_tag in base
    assert "/ui/static/chat-format.js" not in base

    app = APP_JS.read_text(encoding="utf-8")
    chat = (CHAT_FORMAT.parent / "chat.js").read_text(encoding="utf-8")
    assert 'import { initChat } from "./chat.js";' in app
    assert 'import { renderMarkdown } from "./chat-format.js";' in chat
    assert "renderMarkdown(textEl, content);" in chat
    assert "renderMarkdown(turn.textEl, turn.rawContent);" in chat
    assert "turn.rawContent += chunk;" in chat
    assert 'history.push({ role: "assistant", content: turn.rawContent });' in chat
    assert "rawAnswers.set(turn.article, turn.rawContent);" in chat
    assert "innerHTML" not in chat
    assert "innerHTML" not in app


def test_navigation_contains_chat_and_settings_routes() -> None:
    base = BASE_TEMPLATE.read_text(encoding="utf-8")
    nav_items = base[base.index("{% set nav_items = [") : base.index("] %}")]
    for key, href, label in (
        ("dashboard", "/ui", "Главная"),
        ("providers", "/ui/providers", "Сервисы"),
        ("models", "/ui/models", "Модели"),
        ("playground", "/ui/playground", "Чат"),
        ("opencode", "/ui/opencode", "OpenCode"),
        ("logs", "/ui/logs", "Журнал"),
    ):
        assert f'"key": "{key}", "href": "{href}", "label": "{label}"' in nav_items
    assert 'href="/ui/settings"' in base
    assert ">Настройки</a>" in base
    assert 'aria-current="page"' in base

    playground = PLAYGROUND_TEMPLATE.read_text(encoding="utf-8")
    assert "{% block title %}Чат — FreeProxyAPI{% endblock %}" in playground
    assert "<h1>Чат</h1>" in playground
    assert "data-chat-transcript" in playground
    assert "data-chat-model" in playground

    css = APP_CSS.read_text(encoding="utf-8")
    assert ".chat-turn__text strong" in css
    assert ".chat-turn__text em" in css
    assert ".chat-turn__text .code-block" in css


def test_packaged_chat_format_asset_exists() -> None:
    resource = importlib.resources.files("freeproxy") / "static" / "ui" / "chat-format.js"
    assert resource.is_file()
    text = resource.read_text(encoding="utf-8")
    assert "export default api" in text
    assert "export function parseInline" in text
    assert "export function renderMarkdown" in text
