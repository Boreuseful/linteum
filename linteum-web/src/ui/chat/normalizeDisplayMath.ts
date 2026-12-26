/**
 * `remark-math` parses `$...$` / `$$...$$` only. Models also emit the LaTeX
 * delimiters `\(...\)` (inline) and `\[...\]` (display), which Markdown would
 * otherwise escape into literal brackets. Rewrite them into dollar math before
 * parsing, skipping fenced code blocks and inline code spans.
 *
 * `remark-math` also treats `$$x$$` on a single line as inline math. Papers,
 * GitHub and the VS Code Markdown preview render it as display math, so
 * promote a line that consists only of `$$...$$` to a fenced math block before
 * parsing.
 *
 * Fenced code blocks are left untouched; a four-space indent is an indented
 * code block in CommonMark and is therefore not matched either.
 */
export function normalizeDisplayMath(text: string): string {
  if (
    !text.includes("$$") &&
    !text.includes("\\[") &&
    !text.includes("\\(")
  ) {
    return text;
  }

  const lines = text.split("\n");
  const out: string[] = [];
  let pending: string[] = [];
  let fence: string | null = null;

  const flush = () => {
    if (pending.length === 0) return;
    const chunk = pending.join("\n");
    const converted = convertLatexDelimiters(chunk);
    out.push(...promoteSingleLineDisplayMath(converted).split("\n"));
    pending = [];
  };

  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index];
    const trimmed = line.trim();
    const marker = /^(`{3,}|~{3,})/.exec(trimmed);

    if (fence !== null) {
      out.push(line);
      if (marker && trimmed.startsWith(fence) && !trimmed.slice(fence.length).trim()) {
        fence = null;
      }
      continue;
    }

    if (marker) {
      flush();
      fence = marker[1];
      out.push(line);
      continue;
    }

    pending.push(line);
  }
  flush();

  return out.join("\n");
}

function promoteSingleLineDisplayMath(text: string): string {
  const lines = text.split("\n");

  for (let index = 0; index < lines.length; index += 1) {
    const match = /^( {0,3})\$\$([^\n]+?)\$\$[ \t]*\r?$/.exec(lines[index]);
    // `$$a$$ and $$b$$` runs between two formulas; leave it as inline math.
    if (!match || match[2].includes("$$")) continue;

    const indent = match[1];
    lines[index] = `${indent}$$\n${indent}${match[2]}\n${indent}$$`;
  }

  return lines.join("\n");
}

/** Index of the closing backtick run, or -1 when the span is unclosed. */
function findBacktickRun(text: string, start: number, length: number): number {
  let index = start;
  while (index < text.length) {
    if (text[index] !== "`") {
      index += 1;
      continue;
    }
    let run = 1;
    while (text[index + run] === "`") run += 1;
    if (run === length) return index;
    index += run;
  }
  return -1;
}

/**
 * Find `\]` or `\)` while skipping LaTeX `\\` line breaks: `\\[2pt]` is not an
 * opening display delimiter, and `\\]` does not close a math span.
 */
function findClosingDelimiter(text: string, start: number, closing: string): number {
  for (let index = start; index < text.length; index += 1) {
    if (text[index] !== "\\") continue;
    const next = text[index + 1];
    if (next === "\\") {
      index += 1;
      continue;
    }
    if (next === closing) return index;
  }
  return -1;
}

function dedent(text: string): string {
  const lines = text.split("\n");
  let min = Number.POSITIVE_INFINITY;
  for (const line of lines) {
    if (!line.trim()) continue;
    min = Math.min(min, /^[ \t]*/.exec(line)?.[0].length ?? 0);
  }
  if (!Number.isFinite(min) || min === 0) return text;
  return lines.map((line) => line.slice(min)).join("\n");
}

/**
 * Emit a display math block whose lines keep the surrounding indentation, so
 * `\[` inside a list item stays part of that item instead of closing it.
 */
function formatDisplayBlock(content: string, indent: string): string {
  let body = content;
  if (/^[ \t]*\r?\n/.test(body)) {
    body = body.replace(/^[ \t]*\r?\n/, "");
  } else {
    body = body.replace(/^[ \t]+/, "");
  }
  if (/\r?\n[ \t]*$/.test(body)) {
    body = body.replace(/\r?\n[ \t]*$/, "");
  } else {
    body = body.replace(/[ \t]+$/, "");
  }

  const lines = dedent(body)
    .split("\n")
    .map((line) => (line.trim() ? indent + line : line));
  return `$$\n${lines.join("\n")}\n${indent}$$`;
}

function convertLatexDelimiters(text: string): string {
  let result = "";
  let index = 0;

  while (index < text.length) {
    const char = text[index];

    if (char === "`") {
      let run = 1;
      while (text[index + run] === "`") run += 1;
      const close = findBacktickRun(text, index + run, run);
      if (close === -1) {
        result += text.slice(index, index + run);
        index += run;
        continue;
      }
      result += text.slice(index, close + run);
      index = close + run;
      continue;
    }

    if (char === "\\") {
      const next = text[index + 1];
      if (next === "\\") {
        result += "\\\\";
        index += 2;
        continue;
      }
      if (next === "[" || next === "(") {
        const closing = next === "[" ? "]" : ")";
        const close = findClosingDelimiter(text, index + 2, closing);
        if (close !== -1) {
          const content = text.slice(index + 2, close);
          if (next === "[") {
            const beforeLine = text.slice(
              text.lastIndexOf("\n", index - 1) + 1,
              index,
            );
            const after = text.slice(close + 2);
            const lineEnd = after.indexOf("\n");
            const restOfLine = lineEnd === -1 ? after : after.slice(0, lineEnd);
            if (/^\s*$/.test(beforeLine) && /^\s*$/.test(restOfLine)) {
              const indent = /^[ \t]*/.exec(beforeLine)?.[0] ?? "";
              result += formatDisplayBlock(content, indent);
            } else {
              result += "$$" + content + "$$";
            }
          } else {
            result += "$" + content.trim() + "$";
          }
          index = close + 2;
          continue;
        }
      }
    }

    result += char;
    index += 1;
  }

  return result;
}

/**
 * True when `block` is a fenced code block and its closing fence is present.
 * CommonMark parses an unterminated fence as a code block that runs to EOF, so
 * the node position alone cannot tell a streaming block from a finished one.
 */
export function isFenceClosed(block: string): boolean {
  const lines = block.trimEnd().split("\n");
  const open = /^\s*(`{3,}|~{3,})/.exec(lines[0] ?? "");
  const close = /^\s*(`{3,}|~{3,})[ \t]*$/.exec(lines[lines.length - 1] ?? "");
  if (!open || !close) return false;
  return close[1][0] === open[1][0] && close[1].length >= open[1].length;
}
