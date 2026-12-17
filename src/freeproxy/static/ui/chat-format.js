"use strict";

/*
 * Safe inline markdown emphasis for the chat transcript.
 *
 * parseInline() turns **strong**, __strong__, *em*, _em_, ***strong+em***
 * and nested combinations into plain token trees. It never interprets markup:
 * angles, tags and scripts stay ordinary text. renderChatText() builds DOM
 * nodes exclusively with createTextNode/createElement, so a reply can never
 * inject HTML into the console.
 */
(() => {
  const WORD_CHAR = /[\p{L}\p{N}]/u;
  const ESCAPABLE = new Set(["\\", "*", "_"]);

  function isWordChar(char) {
    return typeof char === "string" && char.length > 0 && WORD_CHAR.test(char);
  }

  function canOpen(text, start, run, marker) {
    const next = text[start + run];
    if (next === undefined || /\s/.test(next)) {
      return false;
    }
    if (marker === "_") {
      const prev = text[start - 1];
      if (prev !== undefined && isWordChar(prev)) {
        return false;
      }
    }
    return true;
  }

  function canClose(text, start, run, marker) {
    const prev = text[start - 1];
    if (prev === undefined || /\s/.test(prev)) {
      return false;
    }
    if (marker === "_") {
      const next = text[start + run];
      if (next !== undefined && isWordChar(next)) {
        return false;
      }
    }
    return true;
  }

  function tryOpen(text, start, run, marker, end) {
    if (!canOpen(text, start, run, marker)) {
      return null;
    }
    if (run === 1) {
      const inner = parseTokens(text, start + 1, marker, 1, end);
      if (!inner.closed) {
        return null;
      }
      return { token: { type: "em", children: inner.tokens }, next: inner.next };
    }
    if (run === 2) {
      const inner = parseTokens(text, start + 2, marker, 2, end);
      if (!inner.closed) {
        return null;
      }
      return { token: { type: "strong", children: inner.tokens }, next: inner.next };
    }
    if (run === 3) {
      const inner = parseTokens(text, start + 3, marker, 3, end);
      if (!inner.closed) {
        return null;
      }
      return {
        token: {
          type: "strong",
          children: [{ type: "em", children: inner.tokens }],
        },
        next: inner.next,
      };
    }
    return null;
  }

  function parseTokens(text, start, stopMarker, stopCount, end) {
    const tokens = [];
    let buffer = "";
    const flush = () => {
      if (buffer) {
        tokens.push({ type: "text", text: buffer });
        buffer = "";
      }
    };
    let index = start;
    while (index < end) {
      const char = text[index];
      if (char === "\\" && index + 1 < end && ESCAPABLE.has(text[index + 1])) {
        buffer += text[index + 1];
        index += 2;
        continue;
      }
      if (char === "*" || char === "_") {
        let run = 1;
        while (index + run < end && text[index + run] === char) {
          run += 1;
        }
        if (stopMarker === char && run >= stopCount && canClose(text, index, run, char)) {
          flush();
          return { tokens, next: index + stopCount, closed: true };
        }
        const opened = tryOpen(text, index, run, char, end);
        if (opened) {
          flush();
          tokens.push(opened.token);
          index = opened.next;
          continue;
        }
        buffer += char.repeat(run);
        index += run;
        continue;
      }
      buffer += char;
      index += 1;
    }
    flush();
    return { tokens, next: end, closed: false };
  }

  function parseInline(source) {
    const text = source === undefined || source === null ? "" : String(source);
    return parseTokens(text, 0, null, 0, text.length).tokens;
  }

  function appendTokens(parent, tokens, doc) {
    for (const token of tokens) {
      if (token.type === "text") {
        parent.appendChild(doc.createTextNode(token.text));
      } else {
        const element = doc.createElement(token.type === "strong" ? "strong" : "em");
        appendTokens(element, token.children || [], doc);
        parent.appendChild(element);
      }
    }
  }

  function renderChatText(container, text, options) {
    if (!container) {
      return;
    }
    const value = text === undefined || text === null ? "" : String(text);
    if (options && options.markdown === false) {
      container.textContent = value;
      return;
    }
    const doc = container.ownerDocument || document;
    const fragment = doc.createDocumentFragment();
    appendTokens(fragment, parseInline(value), doc);
    container.replaceChildren(fragment);
  }

  const api = { parseInline, renderChatText };
  if (typeof window !== "undefined") {
    window.FreeProxyChatFormat = api;
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})();
