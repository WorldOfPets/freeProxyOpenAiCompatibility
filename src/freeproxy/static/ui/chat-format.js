"use strict";

/*
 * Safe markdown rendering for assistant replies.
 *
 * Only **strong**, __strong__, *em*, _em_, ***strong+em***, escapes and
 * line-wise fenced code blocks are rendered. All nodes are built with
 * createTextNode/createElement; raw HTML, links and scripts stay literal text.
 */

const WORD_CHAR = /[\p{L}\p{N}]/u;
const ESCAPABLE = new Set(["\\", "*", "_"]);
const MAX_DEPTH = 16;
const MIN_WORK_BUDGET = 50000;
const WORK_PER_CHAR = 8;
const MAX_WORK_BUDGET = 2000000;
const FENCE_OPEN = /^ {0,3}(`{3,}|~{3,})(.*)$/;
const FENCE_CLOSE = /^ {0,3}(`{3,}|~{3,})\s*$/;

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

function tryOpen(text, start, run, marker, end, depth, ctx) {
  if (depth >= MAX_DEPTH || !canOpen(text, start, run, marker)) {
    return null;
  }
  if (run === 1) {
    const inner = parseTokens(text, start + 1, marker, 1, end, depth + 1, ctx);
    if (!inner.closed) {
      return null;
    }
    return { token: { type: "em", children: inner.tokens }, next: inner.next };
  }
  if (run === 2) {
    const inner = parseTokens(text, start + 2, marker, 2, end, depth + 1, ctx);
    if (!inner.closed) {
      return null;
    }
    return { token: { type: "strong", children: inner.tokens }, next: inner.next };
  }
  if (run === 3) {
    const inner = parseTokens(text, start + 3, marker, 3, end, depth + 1, ctx);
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

function parseTokens(text, start, stopMarker, stopCount, end, depth, ctx) {
  const tokens = [];
  let buffer = "";
  const flush = () => {
    if (buffer) {
      tokens.push({ type: "text", text: buffer });
      buffer = "";
    }
  };
  const abort = (index) => {
    flush();
    return { tokens, next: index, closed: false, aborted: true };
  };
  let index = start;
  while (index < end) {
    if (ctx.exhausted || ctx.work >= ctx.limit) {
      ctx.exhausted = true;
      return abort(index);
    }
    ctx.work += 1;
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
      ctx.work += run - 1;
      if (ctx.exhausted || ctx.work >= ctx.limit) {
        ctx.exhausted = true;
        return abort(index);
      }
      if (stopMarker === char && run >= stopCount && canClose(text, index, run, char)) {
        flush();
        return { tokens, next: index + stopCount, closed: true };
      }
      const opened = tryOpen(text, index, run, char, end, depth, ctx);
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

export function parseInline(source) {
  const text = source === undefined || source === null ? "" : String(source);
  const limit = Math.min(
    MAX_WORK_BUDGET,
    Math.max(MIN_WORK_BUDGET, text.length * WORK_PER_CHAR),
  );
  const ctx = { work: 0, limit, exhausted: false };
  const result = parseTokens(text, 0, null, 0, text.length, 0, ctx);
  if (result.aborted && result.next < text.length) {
    const tail = text.slice(result.next);
    const last = result.tokens[result.tokens.length - 1];
    if (last && last.type === "text") {
      last.text += tail;
    } else {
      result.tokens.push({ type: "text", text: tail });
    }
  }
  return result.tokens;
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

export function renderChatText(container, text, options) {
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

function parseFenceOpen(line) {
  const match = FENCE_OPEN.exec(line);
  if (!match) {
    return null;
  }
  const marker = match[1];
  const info = match[2] || "";
  if (marker[0] === "`" && info.includes("`")) {
    return null;
  }
  return { char: marker[0], length: marker.length };
}

function isFenceClose(line, open) {
  const match = FENCE_CLOSE.exec(line);
  if (!match) {
    return false;
  }
  const marker = match[1];
  return marker[0] === open.char && marker.length >= open.length;
}

export function renderMarkdown(container, source) {
  if (!container) {
    return;
  }
  const value = source === undefined || source === null ? "" : String(source);
  const doc = container.ownerDocument || document;
  const fragment = doc.createDocumentFragment();
  const lines = value.replace(/\r\n?/g, "\n").split("\n");
  let buffer = [];
  const flushText = () => {
    if (buffer.length === 0) {
      return;
    }
    const text = buffer.join("\n");
    buffer = [];
    const segment = doc.createDocumentFragment();
    appendTokens(segment, parseInline(text), doc);
    fragment.appendChild(segment);
  };
  let index = 0;
  while (index < lines.length) {
    const open = parseFenceOpen(lines[index]);
    if (open) {
      let closeIndex = -1;
      for (let scan = index + 1; scan < lines.length; scan += 1) {
        if (isFenceClose(lines[scan], open)) {
          closeIndex = scan;
          break;
        }
      }
      if (closeIndex === -1) {
        const hadText = buffer.length > 0;
        const remainder = lines.slice(index).join("\n");
        flushText();
        fragment.appendChild(doc.createTextNode(hadText ? `\n${remainder}` : remainder));
        index = lines.length;
        break;
      }
      flushText();
      const pre = doc.createElement("pre");
      pre.className = "code-block";
      const code = doc.createElement("code");
      code.textContent = lines.slice(index + 1, closeIndex).join("\n");
      pre.appendChild(code);
      fragment.appendChild(pre);
      index = closeIndex + 1;
      continue;
    }
    buffer.push(lines[index]);
    index += 1;
  }
  flushText();
  container.replaceChildren(fragment);
}

const api = { parseInline, renderChatText, renderMarkdown };
export default api;
