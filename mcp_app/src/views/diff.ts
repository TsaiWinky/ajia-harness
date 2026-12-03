import type { HostBridge } from "../host";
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

export function renderDiffStatBody(
  statText: string, onSelectFile: (path: string) => void, files: string[] = [],
): HTMLElement {
  const lines = statText.split(/\r?\n/);
  const firstFile = lines[0].startsWith("Commits on branch ") ? lines.indexOf("") + 1 : 0;
  const lastLine = lines.at(-1)?.trim() ?? "";
  const fileLines = lines.slice(firstFile, DIFF_STAT_TOTALS.test(lastLine) ? -1 : undefined);
  if (!fileLines.length) return el("pre", "raw-pre", statText);

  const list = el("ul", "diff-stat-list");
  for (const [index, line] of fileLines.entries()) {
    const entry = line.match(/^(.+)\s+\|\s+(?:(\d+)(?:\s+([+-]+))?|(Bin\s+.+))\s*$/);
    if (!entry) return el("pre", "raw-pre", statText);
    const [, name, count, marks, binary] = entry;
    const displayPath = name.trim();
    const path = resolveDiffStatPath(displayPath, files);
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
    row.appendChild(el("span", "diff-stat-count", binary?.trimEnd() ?? count));
    if (marks) {
      const bar = row.appendChild(el("span", "diff-stat-bar"));
      bar.setAttribute("aria-hidden", "true");
      const added = marks.replaceAll("-", "").length;
      if (added) bar.appendChild(el("span", "diff-stat-add")).style.flexGrow = String(added);
      if (added < marks.length) {
        bar.appendChild(el("span", "diff-stat-del")).style.flexGrow = String(marks.length - added);
      }
    }
  }

  if (!firstFile) return list;
  const body = el("div");
  body.append(el("pre", "raw-pre", lines.slice(0, firstFile - 1).join("\n")), list);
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

function pairLinesForSplit(lines: DiffLine[]): Array<[DiffLine | null, DiffLine | null]> {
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

function buildUnifiedTable(file: ParsedDiffFile): HTMLTableElement {
  const table = el("table", "diff-table unified");
  const tbody = document.createElement("tbody");
  for (const hunk of file.hunks || []) {
    const hRow = el("tr", "diff-hunk-row");
    const hTd = el("td", "", hunk.header || "@@");
    hTd.colSpan = 4;
    hRow.appendChild(hTd);
    tbody.appendChild(hRow);
    for (const line of hunk.lines || []) {
      const tr = el("tr", `diff-line ${line.type || "context"}`);
      tr.appendChild(el("td", "diff-ln", line.old_line ?? ""));
      tr.appendChild(el("td", "diff-ln", line.new_line ?? ""));
      const sign = line.type === "add" ? "+" : line.type === "del" ? "-" : line.type === "meta" ? "\\" : " ";
      tr.appendChild(el("td", "diff-sign", sign));
      tr.appendChild(el("td", "diff-code", line.content || ""));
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
    for (const [left, right] of pairLinesForSplit(hunk.lines || [])) {
      const tr = el("tr", "diff-line");
      if (left) {
        const cls = left.type === "del" ? "split-del" : "";
        tr.appendChild(el("td", `diff-ln ${cls}`, left.old_line ?? ""));
        const code = tr.appendChild(el("td", `diff-code ${cls}`));
        code.appendChild(el("span", "diff-marker", left.type === "del" ? "- " : "  "));
        code.appendChild(document.createTextNode(left.content || ""));
      } else {
        tr.appendChild(el("td", "diff-ln split-empty", ""));
        tr.appendChild(el("td", "diff-code split-empty", ""));
      }
      if (right) {
        const cls = right.type === "add" ? "split-add" : "";
        tr.appendChild(el("td", `diff-ln split-div ${cls}`, right.new_line ?? ""));
        const code = tr.appendChild(el("td", `diff-code ${cls}`));
        code.appendChild(el("span", "diff-marker", right.type === "add" ? "+ " : "  "));
        code.appendChild(document.createTextNode(right.content || ""));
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
  changedFiles: string[];
  selectedFile: string | null;
  viewMode: "unified" | "split";
  loading: Set<string | null>;
  errors: Map<string | null, string>;
  cache: Map<string | null, DiffPayload>;
}

export function createLazyDiffState(taskId: string, changedFiles: string[]): LazyDiffState {
  return {
    taskId,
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
  onNotice: (tone: "ok" | "warn" | "danger", text: string) => void;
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
      const res = await rpc.getTaskDiff(diffState.taskId, selectedFile, 0, 60000);
      if (res.error) {
        diffState.errors.set(selectedFile, res.error);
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
  const leftControls = toolbar.appendChild(el("div", "diff-toolbar-group"));

  const fileSelect = el("select", "select-input");
  fileSelect.setAttribute("aria-label", "选择 Diff 文件");
  // A file selected from an earlier round can still be inspected by path.
  const paths = selectedFile && !filesForPicker.includes(selectedFile)
    ? [...filesForPicker, selectedFile] : filesForPicker;
  const allOpt = el("option", "", `全部文件（${paths.length}）`);
  allOpt.value = "";
  fileSelect.appendChild(allOpt);
  for (const path of paths) {
    const opt = el("option", "", path);
    opt.value = path;
    fileSelect.appendChild(opt);
  }
  fileSelect.value = diffState.selectedFile ?? "";
  fileSelect.addEventListener("change", () => {
    selectFile(fileSelect.value || null);
  });
  const picker = leftControls.appendChild(el("label", "diff-picker icon-label"));
  picker.append(icons.fileText(), fileSelect);

  const rightControls = toolbar.appendChild(el("div", "diff-toolbar-group"));
  const refreshBtn = rightControls.appendChild(el("button", "btn btn-sm dashboard-action diff-refresh"));
  refreshBtn.type = "button";
  refreshBtn.title = "刷新 Diff";
  refreshBtn.setAttribute("aria-label", refreshBtn.title);
  refreshBtn.disabled = diffState.loading.has(selectedFile);
  refreshBtn.appendChild(icons.refresh());
  refreshBtn.addEventListener("click", reload);
  const modeTabs = rightControls.appendChild(el("div", "diff-mode-tabs seg-tabs"));
  modeTabs.setAttribute("role", "group");
  modeTabs.setAttribute("aria-label", "切换代码视图");
  for (const [mode, label] of [["unified", "单栏"], ["split", "双栏"]] as const) {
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

  const copyBtn = el("button", "btn btn-sm", "复制 Diff");
  copyBtn.type = "button";
  copyBtn.disabled = !currentPayload?.diff;
  copyBtn.addEventListener("click", async () => {
    if (!currentPayload?.diff) return;
    try {
      await navigator.clipboard.writeText(currentPayload.diff);
      copyBtn.textContent = "已复制";
    } catch {
      copyBtn.textContent = "复制受限";
    }
    window.setTimeout(() => {
      copyBtn.textContent = "复制 Diff";
    }, 1200);
  });
  rightControls.appendChild(copyBtn);

  // File chips bar for quick switching
  if (paths.length > 1) {
    const fileBar = container.appendChild(el("div", "diff-file-chips"));
    const allChip = el("button", `chip-btn ${diffState.selectedFile === null ? "active" : ""}`, "全部");
    allChip.type = "button";
    allChip.setAttribute("aria-pressed", String(diffState.selectedFile === null));
    allChip.addEventListener("click", () => selectFile(null));
    fileBar.appendChild(allChip);

    for (const fp of paths) {
      const shortName = fp.split("/").pop() || fp;
      const chip = el("button", `chip-btn icon-label ${diffState.selectedFile === fp ? "active" : ""}`);
      chip.append(icons.fileText(), el("span", "", shortName));
      chip.type = "button";
      chip.setAttribute("aria-pressed", String(diffState.selectedFile === fp));
      chip.title = fp;
      chip.addEventListener("click", () => selectFile(fp));
      fileBar.appendChild(chip);
    }
  }

  if (diffState.loading.has(selectedFile)) {
    container.appendChild(el("div", "empty-box", "正在加载代码变更…")).setAttribute("role", "status");
    return;
  }

  if (error) {
    const errBox = container.appendChild(el("div", "alert danger"));
    errBox.setAttribute("role", "alert");
    errBox.appendChild(el("span", "", `加载 Diff 失败：${error}`));
    const retryBtn = el("button", "btn btn-sm icon-label");
    retryBtn.type = "button";
    retryBtn.append(icons.refresh(), document.createTextNode("重试"));
    retryBtn.addEventListener("click", reload);
    errBox.appendChild(retryBtn);
    return;
  }

  const parsed = currentPayload?.parsed_diff;
  const files = parsed?.files || [];
  if (!files.length) {
    container.appendChild(el("div", "empty-box", "当前任务或所选文件暂无代码 Diff。"));
    return;
  }

  if (currentPayload?.truncated) {
    container.appendChild(
      el(
        "div",
        "alert warn",
        "Diff 超过单次预览上限，已截断显示；可通过上方文件选择器按单文件查看完整改动。"
      )
    );
  }

  const stack = container.appendChild(el("div", "diff-stack"));
  for (const file of files) {
    const card = stack.appendChild(el("section", "diff-file-card"));
    const head = card.appendChild(el("div", "diff-file-head"));
    const titleWrap = head.appendChild(el("div", "diff-file-title"));
    titleWrap.appendChild(icons.fileText());
    titleWrap.appendChild(el("span", `file-badge ${file.status}`, statusBadgeLetter(file.status)));
    const path = file.old_path ? `${file.old_path} → ${file.path}` : file.path;
    titleWrap.appendChild(el("h3", "diff-file-path mono", path));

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
        openBtn.append(icons.externalLink(), document.createTextNode("打开源码"));
        openBtn.title = "在 IDE 侧边栏打开源码";
        openBtn.addEventListener("click", () => void hostOpts.onOpenFile(file.path));
        actions.appendChild(openBtn);
      }

      if (canAttach) {
        const attachBtn = el("button", "btn btn-xs", "附带到对话");
        attachBtn.type = "button";
        attachBtn.title = "将该文件 Diff 附带为下一条对话消息的上下文";
        attachBtn.addEventListener("click", async () => {
          const ok = await hostOpts.host.attachModelContext(
            `Diff: ${file.path}`,
            formatFileDiffForContext(diffState.taskId, file)
          );
          if (ok) {
            hostOpts.onNotice("ok", `已将 ${file.path} 的 Diff 附带到输入框上下文。`);
          }
        });
        actions.appendChild(attachBtn);
      }
    }

    const body = card.appendChild(el("div", "diff-file-body"));
    if (file.is_binary) {
      body.appendChild(el("div", "empty-box", "二进制文件改动，不展示文本 Diff。"));
    } else if (!file.hunks?.length) {
      body.appendChild(el("div", "empty-box", "无文本 hunk（可能为空文件改动或已被截断）。"));
    } else {
      body.appendChild(
        diffState.viewMode === "split" ? buildSplitTable(file) : buildUnifiedTable(file)
      );
    }
  }
}
