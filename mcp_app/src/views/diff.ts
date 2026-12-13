import type { HostBridge } from "../host";
import { message, t, translateTaskError } from "../i18n";
import * as icons from "../icons";
import { el, type FileClickHandler } from "../markdown";
import type { HarnessRpc } from "../rpc";
import type { DiffLine, DiffPayload, ParsedDiffFile } from "../types";

const DIFF_STAT_TOTALS = /^\d+ files? changed(?:, (\d+) insertions?\(\+\))?(?:, (\d+) deletions?\(-\))?$/;
const GIT_PATH_ESCAPES: Record<string, string> = {
  '"': '"', "\\": "\\", a: "\x07", b: "\b", f: "\f", n: "\n", r: "\r", t: "\t", v: "\v",
};

export function renderDiffStatSummary(stat: string): HTMLSpanElement | null {
  const lastLine = stat.slice(stat.lastIndexOf("\n") + 1).trim();
  const totals = lastLine.match(DIFF_STAT_TOTALS);
  if (!totals) return null;

  const [, additions, deletions] = totals;
  if (!additions && !deletions) return null;
  const badge = el("span", "pill muted mono diff-stat-totals");
  badge.append(
    el("span", "stat-add", `+${additions ?? "0"}`),
    document.createTextNode(" / "),
    el("span", "stat-del", `-${deletions ?? "0"}`),
  );
  return badge;
}

function resolveDiffStatPath(path: string, files: string[]): string | undefined {
  if (files.includes(path)) return path;

  // Git may abbreviate renames as src/{old => new}.ts or elide a long path's prefix.
  const quotedPath = /^"((?:[^"\\]|\\.)*)"$/;
  const rename = path.match(/^(.*)\{[^{}]* => ([^{}]*)\}(.*)$/);
  const arrow = path.lastIndexOf(" => ");
  const destination = rename ? rename[1] + rename[2] + rename[3]
    : arrow >= 0 && !quotedPath.test(path) ? path.slice(arrow + 4) : path;
  const shortened = destination.startsWith("...");
  const quoted = destination.match(quotedPath)?.[1];
  const escaped = shortened && destination.endsWith('"') ? destination.slice(3, -1) : quoted;
  const visible = escaped === undefined ? (shortened ? destination.slice(3) : destination)
    : escaped.replace(/(?:\\[0-7]{3})+|\\(["\\abfnrtv])/g, (escape, char?: string) => {
      if (char) return GIT_PATH_ESCAPES[char];
      return new TextDecoder().decode(Uint8Array.from(escape.slice(1).split("\\"), (octal) => parseInt(octal, 8)));
    });
  if (!shortened) return visible;
  const matches = files.filter((file) => file.endsWith(visible));
  return matches.length === 1 ? matches[0] : undefined;
}

type DiffStatEntry = { displayPath: string; path: string | undefined } & (
  { binary: string } | { count: number; addedMarks: number; deletedMarks: number }
);

export function parseDiffStat(statText: string, files: string[] = []) {
  const lines = statText.trim().split(/\r?\n/);
  const firstFile = lines[0].startsWith("Commits on branch ") ? lines.indexOf("") + 1 : 0;
  const lastLine = lines.at(-1)?.trim() ?? "";
  const fileLines = lines.slice(firstFile, DIFF_STAT_TOTALS.test(lastLine) ? -1 : undefined);
  if (!fileLines.length) return null;

  const entries: DiffStatEntry[] = [];
  for (const line of fileLines) {
    const entry = line.match(/^(.+)\s+\|\s+(?:(\d+)(?:\s+([+-]+))?|(Bin\s+.+))\s*$/);
    if (!entry) return null;
    const [, name, count, marks, binary] = entry;
    const displayPath = name.trim();
    const path = resolveDiffStatPath(displayPath, files);
    if (binary) {
      entries.push({ displayPath, path, binary: binary.trimEnd() });
    } else {
      const addedMarks = marks?.replaceAll("-", "").length ?? 0;
      entries.push({ displayPath, path, count: Number(count), addedMarks, deletedMarks: (marks?.length ?? 0) - addedMarks });
    }
  }
  const numberWidth = entries.reduce((width, entry) =>
    "binary" in entry ? width : Math.max(width, String(entry.count).length + 1), 2);
  return { header: firstFile ? lines.slice(0, firstFile - 1).join("\n") : "", entries, numberWidth };
}

function renderDiffStatBar(added: number, deleted: number): HTMLSpanElement {
  const bar = el("span", "diff-stat-bar");
  bar.setAttribute("aria-hidden", "true");
  if (added) bar.appendChild(el("span", "diff-stat-add")).style.flexGrow = String(added);
  if (deleted) bar.appendChild(el("span", "diff-stat-del")).style.flexGrow = String(deleted);
  return bar;
}

export function renderDiffStatValues(entry: DiffStatEntry, compact = false): HTMLSpanElement {
  const isPlain = "binary" in entry || !(entry.addedMarks + entry.deletedMarks);
  const values = el("span", `diff-stat-values mono${compact ? " brief-file-stat" : ""}${isPlain ? " is-plain" : ""}`);
  if ("binary" in entry) {
    values.appendChild(el("span", "diff-stat-count", compact ? "Bin" : entry.binary));
    values.title = entry.binary;
    return values;
  }

  const { count, addedMarks, deletedMarks } = entry;
  const marks = addedMarks + deletedMarks;
  if (!marks) {
    values.appendChild(el("span", "diff-stat-count", count));
    return values;
  }

  // Git can scale mixed +/- graphs to fit its output width.
  if (addedMarks && deletedMarks && count !== marks) {
    values.appendChild(el("span", "diff-stat-estimate", "≈"));
    values.title = t("diffStatEstimate", { count });
  }
  const added = Math.round(count * addedMarks / marks);
  values.append(el("span", "stat-add", `+${added}`), el("span", "stat-del", `-${count - added}`),
    renderDiffStatBar(addedMarks, deletedMarks));
  return values;
}

export function renderDiffStatBody(
  statText: string, onSelectFile: (path: string) => void, files: string[] = [],
): HTMLElement {
  const stat = parseDiffStat(statText, files);
  if (!stat) return el("pre", "raw-pre", statText);

  const list = el("ul", "diff-stat-list");
  list.setAttribute("style", `--diff-stat-number-width: ${stat.numberWidth}ch`);
  for (const [index, entry] of stat.entries.entries()) {
    const { displayPath, path } = entry;
    const item = list.appendChild(el("li"));
    const button = path ? el("button", "diff-stat-row mono") : null;
    if (button && path) {
      button.type = "button";
      button.id = `diff-stat-file-${index}`;
      button.addEventListener("click", () => onSelectFile(path));
    }
    const row = item.appendChild(button ?? el("span", "diff-stat-row mono"));
    const label = row.appendChild(el("span", "diff-stat-path", path ?? displayPath));
    label.title = displayPath;
    row.appendChild(renderDiffStatValues(entry));
  }

  if (!stat.header) return list;
  const body = el("div");
  body.append(el("pre", "raw-pre", stat.header), list);
  return body;
}

function statusBadgeLetter(status: string): string {
  switch (status) {
    case "added":
      return "A";
    case "deleted":
      return "D";
    case "renamed":
      return "R";
    default:
      return "M";
  }
}

function pairDiffLines(lines: DiffLine[]): Array<[DiffLine | null, DiffLine | null]> {
  const rows: Array<[DiffLine | null, DiffLine | null]> = [];
  let i = 0;
  while (i < lines.length) {
    const cur = lines[i];
    if (cur.type === "context" || cur.type === "meta") {
      rows.push([cur, cur]);
      i += 1;
      continue;
    }
    if (cur.type === "del") {
      const dels: DiffLine[] = [];
      const adds: DiffLine[] = [];
      while (i < lines.length && lines[i].type === "del") dels.push(lines[i++]);
      while (i < lines.length && lines[i].type === "add") adds.push(lines[i++]);
      const count = Math.max(dels.length, adds.length);
      for (let k = 0; k < count; k += 1) rows.push([dels[k] ?? null, adds[k] ?? null]);
      continue;
    }
    if (cur.type === "add") {
      rows.push([null, cur]);
      i += 1;
      continue;
    }
    i += 1;
  }
  return rows;
}

type WordChange = { prefix: string; deleted: string; added: string; suffix: string };

function findWordChange(left: DiffLine | null, right: DiffLine | null): WordChange | undefined {
  if (left?.type !== "del" || right?.type !== "add") return;
  const oldText = left.content || "";
  const newText = right.content || "";
  if (oldText === newText || Math.max(oldText.length, newText.length) > 800) return;

  // Compare code points so a highlighted span never splits a surrogate pair.
  const oldChars = Array.from(oldText);
  const newChars = Array.from(newText);
  const sharedLimit = Math.min(oldChars.length, newChars.length);
  let prefixLength = 0;
  while (prefixLength < sharedLimit && oldChars[prefixLength] === newChars[prefixLength]) prefixLength++;
  let suffixLength = 0;
  while (suffixLength < sharedLimit - prefixLength &&
      oldChars[oldChars.length - 1 - suffixLength] === newChars[newChars.length - 1 - suffixLength]) suffixLength++;

  const prefix = oldChars.slice(0, prefixLength).join("");
  const suffix = oldChars.slice(oldChars.length - suffixLength).join("");
  const deleted = oldChars.slice(prefixLength, oldChars.length - suffixLength).join("");
  const added = newChars.slice(prefixLength, newChars.length - suffixLength).join("");
  const sharedTextLength = (prefix + suffix).replace(/\s/g, "").length;
  const changedTextLength = Math.max(deleted.replace(/\s/g, "").length, added.replace(/\s/g, "").length);
  // Indentation alone is not enough to treat two lines as a small edit.
  if (!sharedTextLength || changedTextLength > sharedTextLength * 3) return;
  return { prefix, deleted, added, suffix };
}

function appendDiffCode(cell: HTMLTableCellElement, line: DiffLine, change?: WordChange): void {
  const changed = line.type === "del" ? change?.deleted : change?.added;
  if (!change || !changed) {
    cell.appendChild(document.createTextNode(line.content || ""));
    return;
  }
  cell.append(
    document.createTextNode(change.prefix),
    el("mark", line.type === "del" ? "diff-word-del" : "diff-word-add", changed),
    document.createTextNode(change.suffix),
  );
}

function buildUnifiedTable(file: ParsedDiffFile): HTMLTableElement {
  const table = el("table", "diff-table unified");
  const tbody = document.createElement("tbody");
  for (const hunk of file.hunks || []) {
    const hRow = el("tr", "diff-hunk-row");
    const hTd = el("td", "", hunk.header || "@@");
    hTd.colSpan = 4;
    hRow.appendChild(hTd);
    tbody.appendChild(hRow);
    const lines = hunk.lines || [];
    const changes = new Map<DiffLine, WordChange>();
    for (const [left, right] of pairDiffLines(lines)) {
      const change = findWordChange(left, right);
      if (change && left && right) {
        changes.set(left, change);
        changes.set(right, change);
      }
    }
    for (const line of lines) {
      const tr = el("tr", `diff-line ${line.type || "context"}`);
      tr.appendChild(el("td", "diff-ln", line.old_line ?? ""));
      tr.appendChild(el("td", "diff-ln", line.new_line ?? ""));
      const sign = line.type === "add" ? "+" : line.type === "del" ? "-" : line.type === "meta" ? "\\" : " ";
      tr.appendChild(el("td", "diff-sign", sign));
      appendDiffCode(tr.appendChild(el("td", "diff-code")), line, changes.get(line));
      tbody.appendChild(tr);
    }
  }
  table.appendChild(tbody);
  return table;
}

function buildSplitTable(file: ParsedDiffFile): HTMLTableElement {
  const table = el("table", "diff-table diff-split");
  const columns = table.appendChild(el("colgroup"));
  columns.append(el("col", "diff-ln-col"), el("col"), el("col", "diff-ln-col"), el("col"));
  const tbody = document.createElement("tbody");
  for (const hunk of file.hunks || []) {
    const hRow = el("tr", "diff-hunk-row");
    const hTd = el("td", "", hunk.header || "@@");
    hTd.colSpan = 4;
    hRow.appendChild(hTd);
    tbody.appendChild(hRow);
    for (const [left, right] of pairDiffLines(hunk.lines || [])) {
      const tr = el("tr", "diff-line");
      const change = findWordChange(left, right);
      if (left) {
        const cls = left.type === "del" ? "split-del" : "";
        tr.appendChild(el("td", `diff-ln ${cls}`, left.old_line ?? ""));
        const code = tr.appendChild(el("td", `diff-code ${cls}`));
        code.appendChild(el("span", "diff-marker", left.type === "del" ? "- " : "  "));
        appendDiffCode(code, left, change);
      } else {
        tr.appendChild(el("td", "diff-ln split-empty", ""));
        tr.appendChild(el("td", "diff-code split-empty", ""));
      }
      if (right) {
        const cls = right.type === "add" ? "split-add" : "";
        tr.appendChild(el("td", `diff-ln split-div ${cls}`, right.new_line ?? ""));
        const code = tr.appendChild(el("td", `diff-code ${cls}`));
        code.appendChild(el("span", "diff-marker", right.type === "add" ? "+ " : "  "));
        appendDiffCode(code, right, change);
      } else {
        tr.appendChild(el("td", "diff-ln split-div split-empty", ""));
        tr.appendChild(el("td", "diff-code split-empty", ""));
      }
      tbody.appendChild(tr);
    }
  }
  table.appendChild(tbody);
  return table;
}

function formatFileDiffForContext(taskId: string, file: ParsedDiffFile): string {
  const lines: string[] = [
    `[Ajia Harness Diff Context] task_id=${taskId} file=${file.path} (+${file.additions}/-${file.deletions})`,
  ];
  for (const hunk of file.hunks || []) {
    lines.push(hunk.header || "@@");
    for (const ln of hunk.lines || []) {
      const prefix = ln.type === "add" ? "+" : ln.type === "del" ? "-" : ln.type === "meta" ? "" : " ";
      lines.push(prefix + (ln.content || ""));
    }
  }
  const full = lines.join("\n");
  return full.length > 6000 ? full.slice(0, 6000) + "\n... [truncated]" : full;
}

export interface LazyDiffState {
  taskId: string;
  scope: string;
  round?: number;
  changedFiles: string[];
  selectedFile: string | null;
  viewMode: "unified" | "split";
  loading: Set<string | null>;
  errors: Map<string | null, string>;
  cache: Map<string | null, DiffPayload>;
}

export function createLazyDiffState(taskId: string, changedFiles: string[], scope: string, round?: number): LazyDiffState {
  return {
    taskId,
    scope,
    round,
    changedFiles: [...changedFiles],
    selectedFile: changedFiles.length > 0 ? changedFiles[0] : null,
    viewMode: "unified",
    loading: new Set(),
    errors: new Map(),
    cache: new Map(),
  };
}

export interface DiffHostOptions {
  host: HostBridge;
  onOpenFile: FileClickHandler;
  onNotice: (tone: "ok" | "warn" | "danger", text: () => string) => void;
}

export function renderLazyDiffPanel(
  container: HTMLElement,
  diffState: LazyDiffState,
  filesForPicker: string[],
  rpc: HarnessRpc,
  onRerender: () => void,
  hostOpts?: DiffHostOptions
): void {
  container.replaceChildren();

  const selectedFile = diffState.selectedFile;
  const currentPayload = diffState.cache.get(selectedFile);
  const error = diffState.errors.get(selectedFile);

  const loadDiff = async () => {
    diffState.loading.add(selectedFile);
    try {
      const res = await rpc.getTaskDiff(diffState.taskId, selectedFile, 0, 60000, diffState.round);
      if (res.error) {
        if (diffState.round !== undefined && /has no (?:valid )?recorded snapshot|checkpoint is unavailable/i.test(res.error)) {
          diffState.cache.set(selectedFile, { task_id: diffState.taskId, round_unavailable: true });
        } else {
          diffState.errors.set(selectedFile, res.error);
        }
      } else if ((res.task_id && res.task_id !== diffState.taskId) ||
          (res.file_path && selectedFile && res.file_path !== selectedFile) ||
          (res.parsed_diff && !Array.isArray(res.parsed_diff.files))) {
        diffState.errors.set(selectedFile, t("invalidResponse"));
      } else if (diffState.round !== undefined && res.round !== diffState.round) {
        // Older servers can ignore the round parameter and return the current patch.
        diffState.cache.set(selectedFile, { task_id: diffState.taskId, round_unavailable: true });
      } else {
        diffState.cache.set(selectedFile, res);
        if (Array.isArray(res.changed_files) && res.changed_files.length && !diffState.changedFiles.length) {
          diffState.changedFiles = [...res.changed_files];
        }
      }
    } catch (err) {
      diffState.errors.set(selectedFile, String(err));
    } finally {
      diffState.loading.delete(selectedFile);
      onRerender();
    }
  };

  if (!currentPayload && !diffState.loading.has(selectedFile) && !error) {
    void loadDiff();
  }

  const selectFile = (file: string | null) => {
    diffState.selectedFile = file;
    onRerender();
  };
  const reload = () => {
    diffState.cache.delete(selectedFile);
    diffState.errors.delete(selectedFile);
    onRerender();
  };

  const toolbar = container.appendChild(el("div", "diff-toolbar"));
  const paths = selectedFile && !filesForPicker.includes(selectedFile)
    ? [...filesForPicker, selectedFile] : filesForPicker;
  if (paths.length > 8) {
    const fileSelect = el("select", "select-input");
    fileSelect.setAttribute("aria-label", t("diffSelectFile"));
    const allOpt = el("option", "", t("diffAllFiles", { count: paths.length }));
    allOpt.value = "";
    fileSelect.appendChild(allOpt);
    for (const path of paths) {
      const opt = el("option", "", path);
      opt.value = path;
      fileSelect.appendChild(opt);
    }
    fileSelect.value = selectedFile ?? "";
    fileSelect.addEventListener("change", () => selectFile(fileSelect.value || null));
    const picker = toolbar.appendChild(el("label", "diff-picker icon-label"));
    picker.append(icons.fileText(), fileSelect);
  } else if (paths.length === 1) {
    const pathLabel = toolbar.appendChild(el("span", "diff-picker diff-single-path mono", paths[0]));
    pathLabel.title = paths[0];
  } else if (paths.length >= 2) {
    const fileBar = toolbar.appendChild(el("div", "diff-file-chips"));
    const allChip = el("button", `chip-btn ${diffState.selectedFile === null ? "active" : ""}`, t("all"));
    allChip.type = "button";
    allChip.setAttribute("aria-pressed", String(diffState.selectedFile === null));
    allChip.addEventListener("click", () => selectFile(null));
    fileBar.appendChild(allChip);

    for (const fp of paths) {
      const base = fp.split("/").pop() || fp;
      const shortName = paths.some((p) => p !== fp && p.split("/").pop() === base) ? fp : base;
      const chip = el("button", `chip-btn icon-label ${diffState.selectedFile === fp ? "active" : ""}`);
      chip.append(icons.fileText(), el("span", "", shortName));
      chip.type = "button";
      chip.setAttribute("aria-pressed", String(diffState.selectedFile === fp));
      chip.title = fp;
      chip.addEventListener("click", () => selectFile(fp));
      fileBar.appendChild(chip);
    }
  }

  const rightControls = toolbar.appendChild(el("div", "diff-toolbar-group"));
  const refreshBtn = rightControls.appendChild(el("button", "btn btn-sm dashboard-action diff-refresh"));
  refreshBtn.type = "button";
  refreshBtn.title = t("diffRefresh");
  refreshBtn.setAttribute("aria-label", refreshBtn.title);
  refreshBtn.disabled = diffState.loading.has(selectedFile);
  refreshBtn.appendChild(icons.refresh());
  refreshBtn.addEventListener("click", reload);
  const modeTabs = rightControls.appendChild(el("div", "diff-mode-tabs seg-tabs"));
  modeTabs.setAttribute("role", "group");
  modeTabs.setAttribute("aria-label", t("diffChooseMode"));
  for (const [mode, label] of [["unified", t("diffUnified")], ["split", t("diffSplit")]] as const) {
    const button = modeTabs.appendChild(el("button", "seg-tab", label));
    button.type = "button";
    button.id = `diff-mode-${mode}`;
    button.setAttribute("aria-pressed", String(diffState.viewMode === mode));
    button.addEventListener("click", () => {
      if (diffState.viewMode === mode) return;
      diffState.viewMode = mode;
      onRerender();
    });
  }

  const copyBtn = el("button", "btn btn-sm", t("diffCopy"));
  copyBtn.type = "button";
  copyBtn.disabled = !currentPayload?.diff;
  copyBtn.addEventListener("click", async () => {
    if (!currentPayload?.diff) return;
    try {
      await navigator.clipboard.writeText(currentPayload.diff);
      copyBtn.textContent = t("copied");
    } catch {
      copyBtn.textContent = t("clipboardBlocked");
    }
    window.setTimeout(() => {
      copyBtn.textContent = t("diffCopy");
    }, 1200);
  });
  rightControls.appendChild(copyBtn);

  if (diffState.loading.has(selectedFile)) {
    container.appendChild(el("div", "empty-box", t("diffLoading"))).setAttribute("role", "status");
    return;
  }

  if (error) {
    const errBox = container.appendChild(el("div", "alert danger"));
    errBox.setAttribute("role", "alert");
    errBox.appendChild(el("span", "", t("diffError", { error: translateTaskError(error) })));
    const retryBtn = el("button", "btn btn-sm icon-label");
    retryBtn.type = "button";
    retryBtn.append(icons.refresh(), document.createTextNode(t("retry")));
    retryBtn.addEventListener("click", reload);
    errBox.appendChild(retryBtn);
    return;
  }

  if (currentPayload?.round_unavailable) {
    const notice = diffState.round === undefined ? t("diffMissingCurrent")
      : t("diffMissingSnapshot", { round: diffState.round });
    container.appendChild(el("div", "empty-box", notice)).setAttribute("role", "status");
    return;
  }

  const parsed = currentPayload?.parsed_diff;
  const files = parsed?.files || [];
  if (currentPayload?.truncated || parsed?.truncated) {
    let message = t("diffTruncated");
    if (currentPayload?.archive_status === "partial") {
      message = t("diffArchiveTruncated");
    } else if (selectedFile === null && paths.length > 1) {
      message += t("diffSwitchFiles");
    }
    container.appendChild(el("div", "alert warn", message));
  }
  if (!files.length) {
    const message = currentPayload?.archive_status === "missing"
      ? t("diffArchiveMissingFile")
      : t("diffEmpty");
    container.appendChild(el("div", "empty-box", message));
    return;
  }

  const stack = container.appendChild(el("div", "diff-stack"));
  for (const file of files) {
    const card = stack.appendChild(el("section", "diff-file-card"));
    const head = card.appendChild(el("div", "diff-file-head"));
    const titleWrap = head.appendChild(el("div", "diff-file-title"));
    titleWrap.appendChild(icons.fileText());
    titleWrap.appendChild(el("span", `file-badge ${file.status}`, statusBadgeLetter(file.status)));
    const path = file.old_path ? `${file.old_path} → ${file.path}` : file.path;
    titleWrap.appendChild(el("h2", "diff-file-path mono", path));

    const headRight = head.appendChild(el("div", "diff-file-controls"));
    if (file.additions > 0 || file.deletions > 0) {
      const stats = headRight.appendChild(el("div", "diff-file-stats"));
      if (file.additions > 0) stats.appendChild(el("span", "stat-add mono", `+${file.additions}`));
      if (file.deletions > 0) stats.appendChild(el("span", "stat-del mono", `-${file.deletions}`));
    }

    const canAttach = hostOpts?.host.canUpdateContext() && !file.is_binary && file.hunks?.length;
    if (hostOpts && (file.status !== "deleted" || canAttach)) {
      const actions = headRight.appendChild(el("div", "action-row diff-file-actions"));
      if (file.status !== "deleted") {
        const openBtn = el("button", "btn btn-xs icon-label");
        openBtn.type = "button";
        const isCurrent = diffState.round === undefined;
        const label = t(isCurrent ? "openSource" : "openCurrentSource");
        openBtn.append(icons.externalLink(), document.createTextNode(label));
        openBtn.title = t(isCurrent ? "diffOpenSourceTitle" : "diffOpenCurrentTitle");
        openBtn.addEventListener("click", () => void hostOpts.onOpenFile(file.path));
        actions.appendChild(openBtn);
      }

      if (canAttach) {
        const attachBtn = el("button", "btn btn-xs", t("diffAttach"));
        attachBtn.type = "button";
        attachBtn.title = t("diffAttachTitle");
        attachBtn.addEventListener("click", async () => {
          const roundLabel = diffState.round === undefined ? "" : `R${diffState.round} `;
          const ok = await hostOpts.host.attachModelContext(
            `${roundLabel}Diff: ${file.path}`,
            roundLabel + formatFileDiffForContext(diffState.taskId, file)
          );
          if (ok) {
            hostOpts.onNotice("ok", message("diffAttached", { path: file.path }));
          }
        });
        actions.appendChild(attachBtn);
      }
    }

    const body = card.appendChild(el("div", "diff-file-body"));
    if (file.is_binary) {
      body.appendChild(el("div", "empty-box", t("diffBinary")));
    } else if (!file.hunks?.length) {
      body.appendChild(el("div", "empty-box", t("diffNoHunks")));
    } else {
      body.appendChild(
        diffState.viewMode === "split" ? buildSplitTable(file) : buildUnifiedTable(file)
      );
    }
  }
}
