import { getLocale, t, toggleLocale, type Locale } from "./i18n";

export function el<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  className = "",
  text?: string | number | null
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

export function renderLocaleToggle(onLocaleChange: (next: Locale) => void): HTMLButtonElement {
  const button = el("button", "btn btn-sm dashboard-action locale-toggle", getLocale() === "zh" ? "EN" : "中");
  button.type = "button";
  button.title = t("switchLanguage");
  button.setAttribute("aria-label", `${button.textContent} · ${button.title}`);
  button.addEventListener("click", () => {
    onLocaleChange(toggleLocale());
  });
  return button;
}

export type FileClickHandler = (target: string) => void | Promise<void>;

function createLocalFileChip(
  label: string,
  target: string,
  linePart: string | null,
  onFileClick?: FileClickHandler
): HTMLButtonElement {
  const pathOnly = linePart ? target.slice(0, target.length - linePart.length) : target;
  const filename = pathOnly.split(/[\\/]/).pop() || label;
  const lineText = linePart
    ? linePart.replace(/^[:#]L?/, "").replace("-L", "–")
    : "";
  const chipLabel = lineText ? `${filename}:${lineText}` : filename;
  const chip = el("button", "file-ref", chipLabel);
  chip.type = "button";
  chip.title = target;
  let timer: number | undefined;
  chip.addEventListener("click", async () => {
    if (onFileClick) {
      await onFileClick(target);
      return;
    }
    let fb = t("copyFailed");
    try {
      await navigator.clipboard.writeText(target);
      fb = t("copied");
    } catch {
      // clipboard blocked in sandbox
    }
    chip.textContent = fb;
    window.clearTimeout(timer);
    timer = window.setTimeout(() => {
      chip.textContent = chipLabel;
    }, 1200);
  });
  return chip;
}

function markdownLink(
  label: string,
  destination: string,
  depth: number,
  onFileClick?: FileClickHandler
): HTMLElement {
  const target = destination.trim();
  if (!target || /[\u0000-\u001f\u007f]/.test(target)) return el("span", "", label);
  const lineMatch = target.match(/(?::(\d+(?::\d+)?)|#L(\d+(?:-L\d+)?))$/);
  const path = lineMatch ? target.slice(0, lineMatch.index) : target;
  const isLocal =
    /^file:\/{3}/i.test(path) ||
    /^(?:[A-Za-z]:[\\/]|\.{1,2}[\\/])/.test(path) ||
    (!/^[a-z][a-z0-9+.-]*:|^[\\/]{2}|^#|\?/i.test(path) &&
      (Boolean(lineMatch) || /^\/(?:home|Users|tmp|var|opt|workspace|mnt|root)\//.test(path)));
  if (isLocal && path) {
    return createLocalFileChip(label, target, lineMatch ? lineMatch[0] : null, onFileClick);
  }
  if (/^(?:https?:\/\/|mailto:)/i.test(target)) {
    const a = el("a", "md-link");
    a.href = target;
    a.target = "_blank";
    a.rel = "noreferrer noopener";
    appendInlineMarkdown(a, label, depth + 1, onFileClick);
    return a;
  }
  return el("span", "", label);
}

export function appendInlineMarkdown(
  parent: HTMLElement,
  text: string,
  depth = 0,
  onFileClick?: FileClickHandler
): void {
  if (depth >= 8) {
    parent.textContent = text;
    return;
  }
  const tokenRe =
    /`([^`]+)`|\[([^[\]\n]+)\]\((<[^>\n]+>|(?:[^()\n]|\([^()\n]*\))+)\)|\*\*\*(.+?)\*\*\*|\*\*(.+?)\*\*|\*([^*\n]+)\*/g;
  let last = 0;
  for (const match of text.matchAll(tokenRe)) {
    const idx = match.index ?? 0;
    if (idx > last) parent.appendChild(document.createTextNode(text.slice(last, idx)));
    const [token, code, label, destination, combined, bold, italic] = match;
    if (code !== undefined) {
      parent.appendChild(el("code", "", code));
    } else if (label !== undefined && destination !== undefined) {
      parent.appendChild(
        markdownLink(label, destination.replace(/^<(.*)>$/, "$1"), depth, onFileClick)
      );
    } else {
      const emphasis = el(italic === undefined ? "strong" : "em");
      const contents =
        combined === undefined ? emphasis : emphasis.appendChild(el("em"));
      appendInlineMarkdown(contents, combined ?? bold ?? italic ?? "", depth + 1, onFileClick);
      parent.appendChild(emphasis);
    }
    last = idx + token.length;
  }
  if (last < text.length) parent.appendChild(document.createTextNode(text.slice(last)));
}

function appendMarkdownBlocks(
  container: HTMLElement,
  lines: string[],
  depth = 0,
  onFileClick?: FileClickHandler
): void {
  const heading = /^ {0,3}(#{1,4})\s+(.+)/;
  const fence = /^ {0,3}(`{3,})[^`]*$/;
  const quote = /^ {0,3}> ?/;
  const bullet = /^( {0,3})([-*+]|\d{1,9}[.)])([ \t]+)(\S.*)/;

  for (let i = 0; i < lines.length; ) {
    const line = lines[i++];
    if (!line.trim()) continue;
    const opening = line.match(fence);
    const title = line.match(heading);
    const item = line.match(bullet);
    if (opening) {
      const closing = new RegExp(`^ {0,3}${opening[1]}\`*\\s*$`);
      const code: string[] = [];
      while (i < lines.length && !closing.test(lines[i])) code.push(lines[i++]);
      if (i < lines.length) i += 1;
      container.appendChild(el("pre", "raw-pre")).appendChild(el("code", "", code.join("\n")));
    } else if (title) {
      const tag = (`h${Math.min(4, title[1].length + 1)}` as "h2" | "h3" | "h4");
      const node = container.appendChild(el(tag, "md-heading"));
      appendInlineMarkdown(node, title[2].replace(/\s+#+\s*$/, ""), 0, onFileClick);
    } else if (depth < 8 && quote.test(line)) {
      const contents = [line.replace(quote, "")];
      while (i < lines.length && quote.test(lines[i])) contents.push(lines[i++].replace(quote, ""));
      appendMarkdownBlocks(container.appendChild(el("blockquote", "md-quote")), contents, depth + 1, onFileClick);
    } else if (depth < 8 && item) {
      const ordered = /^\d/.test(item[2]);
      const list = container.appendChild(el(ordered ? "ol" : "ul", "md-list"));
      if (ordered) (list as HTMLOListElement).start = parseInt(item[2], 10);
      let current: RegExpMatchArray | null = item;
      while (current) {
        const indent = current[1].length + current[2].length + current[3].length;
        const contents = [current[4]];
        const continuation = " ".repeat(indent);
        while (
          i < lines.length &&
          (lines[i].startsWith(continuation) ||
            (!lines[i].trim() && lines[i + 1]?.startsWith(continuation)))
        ) {
          contents.push(lines[i++].slice(indent));
        }
        appendMarkdownBlocks(list.appendChild(el("li")), contents, depth + 1, onFileClick);
        while (i < lines.length && !lines[i].trim()) i += 1;
        current = lines[i]?.match(bullet) ?? null;
        if (!current || /^\d/.test(current[2]) !== ordered) break;
        i += 1;
      }
    } else {
      appendInlineMarkdown(container.appendChild(el("p", "md-p")), line.trim(), 0, onFileClick);
    }
  }
}

export function renderRichSummary(
  container: HTMLElement,
  text: string | null | undefined,
  onFileClick?: FileClickHandler
): void {
  container.replaceChildren();
  appendMarkdownBlocks(container, String(text || "").split(/\r?\n/), 0, onFileClick);
}

export const GOAL_PREVIEW_LENGTH = 360;

export function cleanPrompt(prompt: string | null | undefined): string {
  let text = String(prompt || "").trim().replace(/\r\n/g, "\n");
  // The prompt has at most one role prefix. Its body can start like another template.
  for (const prefix of [
    /^Investigate the requested question using read-only inspection\.[^\n]*?Stop after reporting your findings\.(?:[ \t]*\n(?:[ \t]*\n)*|$)/,
    /^Implement the request cleanly in the isolated git worktree\.[^\n]*?same language as the user's request\.\s*/,
    /^Perform a strict, pragmatic read-only engineering review without modifying any files\.[^\n]*?same language as the user's request\.(?:[ \t]*\n(?:[ \t]*\n)*|$)/,
    /^请在隔离工作区中清晰地实现需求。注意：不要在 worktree 内自建 \.venv[^\n]*?最终使用简明中文汇报改动、测试结果与注意事项。\s*/,
    /^请以(?:严谨务实的工程审查视角进行|对抗式挑刺视角进行全面的)纯只读审查，不得修改文件。[^\n]*?结构化的最终审阅结论。(?:[ \t]*\n(?:[ \t]*\n)*|$)/,
    /^请进行全面的只读审查[^\n]*\n[ \t]*\n\s*/,
  ]) {
    const match = prefix.exec(text);
    if (match) {
      text = text.slice(match[0].length);
      break;
    }
  }
  return text || t("noGoal");
}

export function summarizePrompt(prompt: string | null | undefined): string {
  const text = cleanPrompt(prompt);
  const chars = Array.from(text);
  return chars.length <= GOAL_PREVIEW_LENGTH
    ? text
    : chars.slice(0, GOAL_PREVIEW_LENGTH).join("").trimEnd() + "…";
}

export function formatTime(ts?: number | null): string {
  if (!ts) return "-";
  try {
    return new Date(ts * 1000).toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return String(ts);
  }
}

export function formatTime24(ts?: number | null): string {
  if (typeof ts !== "number") return "-";
  const date = new Date(ts * 1000);
  if (Number.isNaN(date.getTime())) return "-";

  return [date.getHours(), date.getMinutes(), date.getSeconds()]
    .map((part) => String(part).padStart(2, "0"))
    .join(":");
}

function formatLocalDateTime(ts: number | null | undefined, full: boolean): string | null {
  if (typeof ts !== "number") return null;
  const date = new Date(ts * 1000);
  if (Number.isNaN(date.getTime())) return null;

  const pad = (value: number) => String(value).padStart(2, "0");
  const year = date.getFullYear();
  const day = `${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
  const time = `${pad(date.getHours())}:${pad(date.getMinutes())}`;
  const yearText = `${year < 0 ? "-" : ""}${String(Math.abs(year)).padStart(4, "0")}`;
  const dateText = full || year !== new Date().getFullYear() ? `${yearText}-${day}` : day;
  return full ? `${dateText} ${time}:${pad(date.getSeconds())}` : `${dateText} ${time}`;
}

export function formatDateTime(ts: number | null | undefined): string {
  return formatLocalDateTime(ts, false) ?? "-";
}

export function formatFullDateTime(ts: number | null | undefined): string {
  return formatLocalDateTime(ts, true) ?? "";
}

export function formatShortTime(ts?: number | null): string {
  if (!ts || !Number.isFinite(ts)) return "";
  const date = new Date(ts * 1000);
  if (Number.isNaN(date.getTime())) return "";
  const hours = String(date.getHours()).padStart(2, "0");
  const minutes = String(date.getMinutes()).padStart(2, "0");
  return `${hours}:${minutes}`;
}

export function formatDuration(sec: number): string {
  const s = Math.max(0, Math.floor(sec));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  const pad = (n: number) => String(n).padStart(2, "0");
  return h > 0 ? `${h}:${pad(m)}:${pad(r)}` : `${pad(m)}:${pad(r)}`;
}

const TASK_STATUS_LABELS = {
  queued: "queued",
  running: "running",
  waiting_for_approval: "needsReview",
  completed: "completed",
  failed: "failed",
  cancelled: "cancelled",
} as const;

export function taskStatusLabel(status?: string): string {
  return status && Object.hasOwn(TASK_STATUS_LABELS, status)
    ? t(TASK_STATUS_LABELS[status as keyof typeof TASK_STATUS_LABELS])
    : status || t("unknown");
}

export function statusTone(status?: string): string {
  switch (status) {
    case "waiting_for_approval":
      return "warn";
    case "running":
    case "queued":
      return "info";
    case "completed":
      return "ok";
    case "failed":
    case "cancelled":
      return "danger";
    default:
      return "muted";
  }
}

export function renderTaskProgress(status: string, progress?: number): HTMLElement {
  const percent = Math.min(100, Math.max(0, Math.round((progress || 0) * 100)));
  const row = el("div", "task-progress");
  const track = row.appendChild(el("div", "progress-wrap"));
  track.setAttribute("role", "progressbar");
  track.setAttribute("aria-label", t("progressLabel"));
  track.setAttribute("aria-valuenow", String(percent));
  const fill = track.appendChild(el("div", "progress-fill"));
  fill.style.width = `${Math.max(percent, status === "running" ? 12 : 4)}%`;
  row.appendChild(el("span", "progress-value", `${percent}%`)).setAttribute("aria-hidden", "true");
  return row;
}
