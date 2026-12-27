// Safe DOM-based Markdown renderer (zero innerHTML with untrusted text).
// Supports: fenced code blocks (with copy button), headings, blockquotes,
// nested unordered/ordered lists, task checkboxes (- [x] / - [ ]), GFM tables
// (with horizontal scroll wrapper), horizontal rules, inline code, bold, italic,
// strikethrough, safe links ([label](url) & bare http/https URLs).

const SAFE_PROTOCOLS = new Set(["http:", "https:", "mailto:"]);
const MAX_LIST_DEPTH = 8;

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function sanitizeUrl(raw) {
  const value = String(raw || "").trim();
  if (!value) return null;
  try {
    const parsed = new URL(value);
    if (!SAFE_PROTOCOLS.has(parsed.protocol.toLowerCase())) return null;
    return parsed.href;
  } catch {
    return null;
  }
}

function appendLink(parent, label, rawUrl) {
  const href = sanitizeUrl(rawUrl);
  if (!href) {
    parent.appendChild(document.createTextNode(label));
    return;
  }
  const a = document.createElement("a");
  a.href = href;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  a.textContent = label;
  parent.appendChild(a);
}

// Inline tokenizer pattern (instantiated per call so recursive calls never clobber lastIndex).
const INLINE_PATTERN =
  "(`[^`\\n]+`)|(\\[([^\\]]+)\\]\\(([^)\\s]+)\\))|(\\*\\*([^*\\n]+)\\*\\*)|(__([^_\\n]+)__)|(~~([^~\\n]+)~~)|(\\*([^*\\n]+)\\*)|(https?:\\/\\/[^\\s<>\"'`]+)";

function appendInline(parent, text) {
  const src = String(text ?? "");
  const inlineRe = new RegExp(INLINE_PATTERN, "g");
  let lastIndex = 0;
  let match;

  while ((match = inlineRe.exec(src)) !== null) {
    if (match.index > lastIndex) {
      parent.appendChild(document.createTextNode(src.slice(lastIndex, match.index)));
    }

    if (match[1]) {
      const code = document.createElement("code");
      code.textContent = match[1].slice(1, -1);
      parent.appendChild(code);
    } else if (match[2]) {
      appendLink(parent, match[3], match[4]);
    } else if (match[5]) {
      const strong = document.createElement("strong");
      appendInline(strong, match[6]);
      parent.appendChild(strong);
    } else if (match[7]) {
      const strong = document.createElement("strong");
      appendInline(strong, match[8]);
      parent.appendChild(strong);
    } else if (match[9]) {
      const del = document.createElement("del");
      appendInline(del, match[10]);
      parent.appendChild(del);
    } else if (match[11]) {
      const em = document.createElement("em");
      appendInline(em, match[12]);
      parent.appendChild(em);
    } else if (match[13]) {
      // Strip common trailing punctuation from bare autolinks.
      let urlText = match[13];
      let trailing = "";
      while (/[.,;:!?)]$/.test(urlText)) {
        if (urlText.endsWith(")")) {
          const opens = (urlText.match(/\(/g) || []).length;
          const closes = (urlText.match(/\)/g) || []).length;
          if (closes <= opens) break;
        }
        trailing = urlText.slice(-1) + trailing;
        urlText = urlText.slice(0, -1);
      }
      appendLink(parent, urlText, urlText);
      if (trailing) {
        parent.appendChild(document.createTextNode(trailing));
      }
    }

    lastIndex = match.index + match[0].length;
  }

  if (lastIndex < src.length) {
    parent.appendChild(document.createTextNode(src.slice(lastIndex)));
  }
}

function buildCodeBlock(lang, codeText, onCopy) {
  const wrap = document.createElement("div");
  wrap.className = "md-code-block";

  const head = document.createElement("div");
  head.className = "md-code-head";

  const langSpan = document.createElement("span");
  langSpan.textContent = lang || "code";
  head.appendChild(langSpan);

  const copyBtn = document.createElement("button");
  copyBtn.type = "button";
  copyBtn.className = "md-copy-btn";
  copyBtn.textContent = "复制";
  copyBtn.addEventListener("click", async (ev) => {
    ev.stopPropagation();
    try {
      await navigator.clipboard.writeText(codeText);
      copyBtn.textContent = "已复制";
      setTimeout(() => {
        copyBtn.textContent = "复制";
      }, 1500);
      if (typeof onCopy === "function") onCopy(true);
    } catch {
      if (typeof onCopy === "function") onCopy(false);
    }
  });
  head.appendChild(copyBtn);

  const pre = document.createElement("pre");
  const code = document.createElement("code");
  code.textContent = codeText;
  pre.appendChild(code);

  wrap.appendChild(head);
  wrap.appendChild(pre);
  return wrap;
}

function measureIndent(rawWhitespace) {
  let width = 0;
  for (const ch of rawWhitespace) {
    width += ch === "\t" ? 2 : 1;
  }
  return width;
}

function parseListLine(line) {
  const ulMatch = /^([ \t]*)([-*+])\s+(.*)$/.exec(line);
  if (ulMatch) {
    const indent = measureIndent(ulMatch[1]);
    let content = ulMatch[3];
    const taskMatch = /^\[([ xX])\]\s+(.*)$/.exec(content);
    if (taskMatch) {
      return {
        tag: "ul",
        indent,
        content: taskMatch[2],
        isTask: true,
        checked: taskMatch[1].toLowerCase() === "x",
      };
    }
    return { tag: "ul", indent, content, isTask: false, checked: false };
  }

  const olMatch = /^([ \t]*)(\d+)\.\s+(.*)$/.exec(line);
  if (olMatch) {
    return {
      tag: "ol",
      indent: measureIndent(olMatch[1]),
      content: olMatch[3],
      isTask: false,
      checked: false,
    };
  }
  return null;
}

function buildListItemElement(item) {
  const li = document.createElement("li");
  if (item.isTask) {
    li.className = item.checked ? "md-task-item is-checked" : "md-task-item";
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.className = "md-task-check";
    checkbox.checked = Boolean(item.checked);
    checkbox.disabled = true;
    checkbox.setAttribute("aria-label", item.checked ? "已完成" : "未完成");
    const label = document.createElement("span");
    label.className = "md-task-label";
    appendInline(label, item.content);
    li.append(checkbox, label);
  } else {
    appendInline(li, item.content);
  }
  return li;
}

function parseNestedList(lines, startIdx) {
  const first = parseListLine(lines[startIdx]);
  const root = document.createElement(first.tag);
  if (first.isTask) root.classList.add("md-task-list");

  const stack = [{ indent: first.indent, tag: first.tag, listEl: root, lastLi: null }];
  let i = startIdx;

  while (i < lines.length) {
    const item = parseListLine(lines[i]);
    if (!item) break;

    if (i > startIdx) {
      let top = stack[stack.length - 1];
      if (item.indent > top.indent && top.lastLi && stack.length < MAX_LIST_DEPTH) {
        const nested = document.createElement(item.tag);
        if (item.isTask) nested.classList.add("md-task-list");
        top.lastLi.appendChild(nested);
        stack.push({ indent: item.indent, tag: item.tag, listEl: nested, lastLi: null });
      } else {
        while (stack.length > 1 && item.indent < stack[stack.length - 1].indent) {
          stack.pop();
        }
        top = stack[stack.length - 1];
        if (item.tag !== top.tag && stack.length > 1) {
          stack.pop();
          const parentLi = stack[stack.length - 1].lastLi;
          const siblingList = document.createElement(item.tag);
          if (item.isTask) siblingList.classList.add("md-task-list");
          if (parentLi) {
            parentLi.appendChild(siblingList);
            stack.push({ indent: item.indent, tag: item.tag, listEl: siblingList, lastLi: null });
          } else {
            break;
          }
        } else if (item.tag !== top.tag && stack.length === 1) {
          // Top-level switch between ul and ol ends the current list block cleanly.
          break;
        }
      }
    }

    const active = stack[stack.length - 1];
    if (item.isTask) active.listEl.classList.add("md-task-list");
    const li = buildListItemElement(item);
    active.listEl.appendChild(li);
    active.lastLi = li;
    i += 1;
  }

  return { element: root, nextIndex: i };
}

function splitTableRow(line) {
  let trimmed = String(line ?? "").trim();
  if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
  if (trimmed.endsWith("|") && !trimmed.endsWith("\\|")) trimmed = trimmed.slice(0, -1);

  const cells = [];
  let buf = "";
  for (let idx = 0; idx < trimmed.length; idx += 1) {
    const ch = trimmed[idx];
    if (ch === "\\" && idx + 1 < trimmed.length && trimmed[idx + 1] === "|") {
      buf += "|";
      idx += 1;
    } else if (ch === "|") {
      cells.push(buf.trim());
      buf = "";
    } else {
      buf += ch;
    }
  }
  cells.push(buf.trim());
  return cells;
}

function parseTableSeparator(line) {
  const trimmed = String(line ?? "").trim();
  if (!trimmed.includes("|") && !trimmed.includes("-")) return null;
  if (!trimmed.includes("|")) return null;
  if (!/^\|?[\s:|-]+\|?$/.test(trimmed)) return null;
  const cells = splitTableRow(trimmed);
  if (!cells.length) return null;
  const aligns = [];
  for (const cell of cells) {
    if (!/^:?-{2,}:?$/.test(cell)) return null;
    if (cell.startsWith(":") && cell.endsWith(":")) aligns.push("center");
    else if (cell.endsWith(":")) aligns.push("right");
    else if (cell.startsWith(":")) aligns.push("left");
    else aligns.push("");
  }
  return aligns;
}

function isTableStart(lines, idx) {
  if (idx + 1 >= lines.length) return false;
  const header = lines[idx];
  if (!header || !header.includes("|")) return false;
  const aligns = parseTableSeparator(lines[idx + 1]);
  if (!aligns) return false;
  const headerCells = splitTableRow(header);
  return headerCells.length >= 1 && headerCells.length === aligns.length;
}

function parseTable(lines, startIdx) {
  const headerCells = splitTableRow(lines[startIdx]);
  const aligns = parseTableSeparator(lines[startIdx + 1]) || [];
  let i = startIdx + 2;

  const wrap = document.createElement("div");
  wrap.className = "md-table-wrap";
  const table = document.createElement("table");
  table.className = "md-table";

  const thead = document.createElement("thead");
  const hRow = document.createElement("tr");
  headerCells.forEach((cellText, colIdx) => {
    const th = document.createElement("th");
    if (aligns[colIdx]) th.style.textAlign = aligns[colIdx];
    appendInline(th, cellText);
    hRow.appendChild(th);
  });
  thead.appendChild(hRow);
  table.appendChild(thead);

  const tbody = document.createElement("tbody");
  while (i < lines.length) {
    const rowLine = lines[i];
    if (!rowLine || /^\s*$/.test(rowLine) || !rowLine.includes("|")) break;
    if (/^```/.test(rowLine) || /^(#{1,4})\s+/.test(rowLine)) break;
    const cells = splitTableRow(rowLine);
    const tr = document.createElement("tr");
    for (let colIdx = 0; colIdx < headerCells.length; colIdx += 1) {
      const td = document.createElement("td");
      if (aligns[colIdx]) td.style.textAlign = aligns[colIdx];
      appendInline(td, cells[colIdx] ?? "");
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
    i += 1;
  }

  table.appendChild(tbody);
  wrap.appendChild(table);
  return { element: wrap, nextIndex: i };
}

export function renderMarkdownElement(rawText, { onCopy } = {}) {
  const container = document.createElement("div");
  container.className = "md-body";

  const lines = String(rawText ?? "").replace(/\r\n?/g, "\n").split("\n");
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    // Fenced code block
    const fenceMatch = /^```([A-Za-z0-9_+#.-]*)\s*$/.exec(line);
    if (fenceMatch) {
      const lang = fenceMatch[1] || "";
      const buf = [];
      i += 1;
      while (i < lines.length && !/^```\s*$/.test(lines[i])) {
        buf.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      container.appendChild(buildCodeBlock(lang, buf.join("\n"), onCopy));
      continue;
    }

    // Blank line separator
    if (/^\s*$/.test(line)) {
      i += 1;
      continue;
    }

    // Horizontal rule
    if (/^\s*([-*_])\1{2,}\s*$/.test(line)) {
      const hr = document.createElement("hr");
      hr.className = "md-hr";
      container.appendChild(hr);
      i += 1;
      continue;
    }

    // Heading
    const headingMatch = /^(#{1,4})\s+(.*)$/.exec(line);
    if (headingMatch) {
      const level = headingMatch[1].length;
      const h = document.createElement(`h${level}`);
      appendInline(h, headingMatch[2]);
      container.appendChild(h);
      i += 1;
      continue;
    }

    // Blockquote
    if (/^>\s?/.test(line)) {
      const qLines = [];
      while (i < lines.length && /^>\s?/.test(lines[i])) {
        qLines.push(lines[i].replace(/^>\s?/, ""));
        i += 1;
      }
      const bq = document.createElement("blockquote");
      appendInline(bq, qLines.join("\n"));
      container.appendChild(bq);
      continue;
    }

    // GFM Table
    if (isTableStart(lines, i)) {
      const { element, nextIndex } = parseTable(lines, i);
      container.appendChild(element);
      i = nextIndex;
      continue;
    }

    // Nested unordered / ordered / task list
    if (parseListLine(line)) {
      const { element, nextIndex } = parseNestedList(lines, i);
      container.appendChild(element);
      i = nextIndex;
      continue;
    }

    // Paragraph (preserve soft line breaks inside a paragraph)
    const pLines = [];
    const loopStart = i;
    while (
      i < lines.length &&
      !/^\s*$/.test(lines[i]) &&
      !/^```/.test(lines[i]) &&
      !/^(#{1,4})\s+/.test(lines[i]) &&
      !/^>\s?/.test(lines[i]) &&
      !parseListLine(lines[i]) &&
      !isTableStart(lines, i) &&
      !/^\s*([-*_])\1{2,}\s*$/.test(lines[i])
    ) {
      pLines.push(lines[i]);
      i += 1;
    }
    // Guarantee forward progress even on unrecognized lines (e.g. malformed fences).
    if (i === loopStart) {
      pLines.push(lines[i]);
      i += 1;
    }
    const p = document.createElement("p");
    pLines.forEach((pLine, idx) => {
      if (idx > 0) p.appendChild(document.createElement("br"));
      appendInline(p, pLine);
    });
    container.appendChild(p);
  }

  return container;
}
