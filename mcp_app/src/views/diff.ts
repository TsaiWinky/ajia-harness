import type { HostBridge } from "../host";
import { el } from "../markdown";
import type { HarnessRpc } from "../rpc";
import type { DiffLine, DiffPayload, ParsedDiffFile } from "../types";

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
  const table = el("table", "diff-table split");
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
  filterText: string;
  loading: boolean;
  error: string | null;
  cache: Map<string, DiffPayload>;
}

export function createLazyDiffState(taskId: string, changedFiles: string[]): LazyDiffState {
  return {
    taskId,
    changedFiles: [...changedFiles],
    selectedFile: changedFiles.length > 0 ? changedFiles[0] : null,
    viewMode: "unified",
    filterText: "",
    loading: false,
    error: null,
    cache: new Map(),
  };
}

export interface DiffHostOptions {
  host: HostBridge;
  repoRoot?: string | null;
  onNotice: (tone: "ok" | "warn" | "danger", text: string) => void;
}

export function renderLazyDiffPanel(
  container: HTMLElement,
  diffState: LazyDiffState,
  rpc: HarnessRpc,
  onRerender: () => void,
  hostOpts?: DiffHostOptions
): void {
  container.replaceChildren();

  const cacheKey = diffState.selectedFile ?? "__ALL__";
  const currentPayload = diffState.cache.get(cacheKey);

  const loadDiff = async (targetFile: string | null) => {
    const key = targetFile ?? "__ALL__";
    if (diffState.cache.has(key)) {
      diffState.selectedFile = targetFile;
      diffState.error = null;
      onRerender();
      return;
    }
    diffState.selectedFile = targetFile;
    diffState.loading = true;
    diffState.error = null;
    onRerender();
    try {
      const res = await rpc.getTaskDiff(diffState.taskId, targetFile, 0, 60000);
      if (res.error) {
        diffState.error = res.error;
      } else {
        diffState.cache.set(key, res);
        if (Array.isArray(res.changed_files) && res.changed_files.length && !diffState.changedFiles.length) {
          diffState.changedFiles = [...res.changed_files];
        }
      }
    } catch (err) {
      diffState.error = String(err);
    } finally {
      diffState.loading = false;
      onRerender();
    }
  };

  if (!currentPayload && !diffState.loading && !diffState.error) {
    void loadDiff(diffState.selectedFile);
  }

  // Toolbar
  const toolbar = container.appendChild(el("div", "diff-toolbar"));
  const leftControls = toolbar.appendChild(el("div", "diff-toolbar-group"));

  const fileSelect = el("select", "select-input");
  fileSelect.setAttribute("aria-label", "选择 Diff 文件");
  const allOpt = el("option", "", `全部文件 (${diffState.changedFiles.length || "全部"})`);
  allOpt.value = "";
  fileSelect.appendChild(allOpt);
  for (const path of diffState.changedFiles) {
    const opt = el("option", "", path);
    opt.value = path;
    fileSelect.appendChild(opt);
  }
  fileSelect.value = diffState.selectedFile ?? "";
  fileSelect.addEventListener("change", () => {
    void loadDiff(fileSelect.value || null);
  });
  leftControls.appendChild(fileSelect);

  const rightControls = toolbar.appendChild(el("div", "diff-toolbar-group"));
  const modeBtn = el("button", "btn btn-sm", diffState.viewMode === "unified" ? "视图: 单栏" : "视图: 双栏");
  modeBtn.type = "button";
  modeBtn.addEventListener("click", () => {
    diffState.viewMode = diffState.viewMode === "unified" ? "split" : "unified";
    onRerender();
  });
  rightControls.appendChild(modeBtn);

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
  if (diffState.changedFiles.length > 1) {
    const fileBar = container.appendChild(el("div", "diff-file-chips"));
    const allChip = el("button", `chip-btn ${diffState.selectedFile === null ? "active" : ""}`, "全部");
    allChip.type = "button";
    allChip.setAttribute("aria-pressed", String(diffState.selectedFile === null));
    allChip.addEventListener("click", () => void loadDiff(null));
    fileBar.appendChild(allChip);

    for (const fp of diffState.changedFiles) {
      const shortName = fp.split("/").pop() || fp;
      const chip = el("button", `chip-btn ${diffState.selectedFile === fp ? "active" : ""}`, shortName);
      chip.type = "button";
      chip.setAttribute("aria-pressed", String(diffState.selectedFile === fp));
      chip.title = fp;
      chip.addEventListener("click", () => void loadDiff(fp));
      fileBar.appendChild(chip);
    }
  }

  if (diffState.loading) {
    container.appendChild(el("div", "empty-box", "正在从绑定 Git 快照按需加载 Diff..."));
    return;
  }

  if (diffState.error) {
    const errBox = container.appendChild(el("div", "alert danger"));
    errBox.appendChild(el("span", "", `加载 Diff 失败：${diffState.error}`));
    const retryBtn = el("button", "btn btn-sm", "重试");
    retryBtn.type = "button";
    retryBtn.addEventListener("click", () => {
      diffState.cache.delete(cacheKey);
      void loadDiff(diffState.selectedFile);
    });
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
        const openBtn = el("button", "btn btn-xs", "打开源码");
        openBtn.type = "button";
        openBtn.title = "在 Antigravity 侧边栏打开真实工作区文件";
        openBtn.addEventListener("click", async () => {
          const res = await hostOpts.host.openWorkspaceFile(file.path, hostOpts.repoRoot);
          if (res.outcome === "opened") {
            hostOpts.onNotice("ok", `已在侧边栏打开：${file.path}`);
          } else if (res.outcome === "copied") {
            hostOpts.onNotice("warn", `当前视图无侧边栏，已复制路径：${res.displayPath}`);
          } else {
            hostOpts.onNotice("warn", `无法在当前视图打开文件：${res.displayPath}`);
          }
        });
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
