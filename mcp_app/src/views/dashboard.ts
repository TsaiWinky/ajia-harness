import { el, formatDateTime, formatFullDateTime, renderTaskProgress, statusTone, taskStatusLabel } from "../markdown";
import type { HarnessRpc } from "../rpc";
import type { DashboardPayload, TaskRecord } from "../types";
import { renderPhaseClock, resolveApprovalReason, resolveExplicitEscalationReason, taskPhaseLabel } from "./observability";

export interface DashboardViewState {
  payload: DashboardPayload | null;
  filter: string;
  autoRefresh: boolean;
  showFinished: boolean;
  busy: boolean;
  notice: { tone: "ok" | "danger" | "warn"; text: string } | null;
}

export function createDashboardViewState(payload: DashboardPayload | null): DashboardViewState {
  return {
    payload,
    filter: "all",
    autoRefresh: true,
    showFinished: true,
    busy: false,
    notice: null,
  };
}

export interface DashboardCallbacks {
  rpc: HarnessRpc;
  onOpenTask: (taskId: string, approvalId?: string | null) => void;
  onRefresh: () => Promise<void>;
  onRerender: () => void;
}

const TASK_SELECTION_FIELDS = ["card-title", "task-title-chevron", "task-title-row", "task-id"];
const TASK_CARD_CONTROLS = "button, a, input, textarea, select, label, [role='button']";

function captureTaskSelection(root: HTMLElement) {
  const selection = window.getSelection?.();
  if (!selection?.anchorNode || !selection.focusNode || !selection.toString()) return;

  const capturePoint = (node: Node, offset: number) => {
    const inText = node.nodeType === Node.TEXT_NODE;
    const field = inText ? node.parentElement : node as Element;
    const className = TASK_SELECTION_FIELDS.find((name) => field?.classList?.contains(name));
    if (!field || !className || !root.contains(field) || (inText && field.firstChild !== node)) return;
    const taskId = field.closest<HTMLElement>(".task-card")?.dataset.taskId;
    if (taskId == null) return;
    return { taskId, className, value: field.textContent, inText, offset };
  };
  const anchor = capturePoint(selection.anchorNode, selection.anchorOffset);
  const focus = capturePoint(selection.focusNode, selection.focusOffset);
  if (!anchor || !focus) return;

  return () => {
    const cards = Array.from(root.querySelectorAll<HTMLElement>(".task-card"));
    const findPoint = (point: NonNullable<typeof anchor>) => {
      const card = cards.find((card) => card.dataset.taskId === point.taskId);
      const field = card?.querySelector(`.${point.className}`);
      // Only restore offsets into the same text in the refreshed card.
      if (!field || field.textContent !== point.value) return null;
      if (!point.inText) return point.offset <= field.childNodes.length ? field : null;
      const text = field.firstChild;
      return text?.nodeType === Node.TEXT_NODE && point.offset <= (text.textContent?.length ?? 0) ? text : null;
    };
    const anchorNode = findPoint(anchor);
    const focusNode = findPoint(focus);
    if (anchorNode && focusNode) selection.setBaseAndExtent(anchorNode, anchor.offset, focusNode, focus.offset);
  };
}

function renderTaskCard(
  task: TaskRecord & { title?: string },
  cb: DashboardCallbacks,
  state: DashboardViewState
): HTMLElement {
  const tone = statusTone(task.status);
  const running = task.status === "running" || task.status === "queued";
  const openTask = () => cb.onOpenTask(task.task_id, task.approval?.approval_id ?? null);
  const hasModifiers = (event: MouseEvent | KeyboardEvent) =>
    event.metaKey || event.ctrlKey || event.shiftKey || event.altKey;
  const ignoreClick = (event: MouseEvent) =>
    window.getSelection?.()?.toString() || hasModifiers(event) || event.button !== 0;
  const card = el("article", `card task-card card-clickable tone-${tone}`);
  card.dataset.taskId = task.task_id;
  card.setAttribute("role", "link");
  card.setAttribute("tabindex", "0");
  card.title = task.status === "waiting_for_approval" ? "点击进入决策简报" : "点击查看任务详情";
  card.addEventListener("click", (event) => {
    if ((event.target as Element | null)?.closest?.(TASK_CARD_CONTROLS)) return;
    if (ignoreClick(event)) return;
    openTask();
  });
  card.addEventListener("keydown", (event) => {
    if ((event.target as Element | null)?.closest?.(TASK_CARD_CONTROLS)) return;
    if ((event.key !== "Enter" && event.key !== " ") || event.repeat || hasModifiers(event)) return;
    if (window.getSelection?.()?.toString()) return;
    event.preventDefault();
    openTask();
  });

  const top = card.appendChild(el("div", "task-card-head"));
  const titleBox = top.appendChild(el("div", "task-card-title"));
  const titleRow = titleBox.appendChild(el("span", "task-title-row"));
  const titleText = task.title || task.label || task.task_id;
  const heading = titleRow.appendChild(el("h3", "card-title", titleText));
  heading.title = titleText;
  titleRow.appendChild(el("span", "task-title-chevron", "›")).setAttribute("aria-hidden", "true");

  const subrow = card.appendChild(el("div", "task-card-subrow"));
  const liveCli = running && task.kind === "cli_exec";
  subrow.appendChild(el("span", `pill status-pill ${tone}${running ? " is-live" : ""}`,
    liveCli ? taskPhaseLabel(task) : taskStatusLabel(task.status)));
  const clock = liveCli ? renderPhaseClock(task.live_activity?.phase_started_at) : null;
  if (clock) subrow.appendChild(clock);
  if (titleText !== task.task_id) {
    subrow.appendChild(el("span", "task-id mono muted", task.task_id));
  }
  const time = subrow.appendChild(el("span", "task-meta-time mono muted", formatDateTime(task.created_at)));
  time.title = formatFullDateTime(task.created_at);

  const reason = task.status === "waiting_for_approval" ? resolveApprovalReason(task, task.approval) : null;
  if (reason) {
    const manual = reason.kind === "manual";
    const bar = card.appendChild(el("div", `task-escalation-reason ${manual ? "tone-info is-manual" : "tone-warn"}`));
    bar.title = `${reason.label}${reason.text}`;
    bar.appendChild(el("span", "task-escalation-icon", manual ? "ℹ" : "⚠")).setAttribute("aria-hidden", "true");
    const message = bar.appendChild(el("span", "task-escalation-text"));
    message.appendChild(el("strong", "", reason.label));
    message.appendChild(document.createTextNode(reason.text));
  }

  if (running && !liveCli) card.appendChild(renderTaskProgress(task.status, task.progress));

  const currentAction = liveCli ? task.live_activity?.current_action : null;
  const prompt = task.cli_spec?.prompt;
  const promptExcerpt = prompt && prompt.trim() !== reason?.text ? prompt.slice(0, 120) : "";
  const summary =
    currentAction || resolveExplicitEscalationReason(task, task.approval) ||
    task.error ||
    task.final_message ||
    promptExcerpt;
  const excerpt = reason && summary.trim() === reason.text
    ? [task.final_message, promptExcerpt].find((text) => text?.trim() && text.trim() !== reason.text)
    : summary;
  if (excerpt) {
    card.appendChild(el("p", currentAction ? "task-excerpt live-action" : "task-excerpt", excerpt));
  }

  if ((task.status === "failed" || task.status === "cancelled") && task.kind === "cli_exec") {
    const actions = card.appendChild(el("div", "action-row task-card-actions"));
    const retryBtn = el("button", "btn btn-sm", "Retry");
    retryBtn.type = "button";
    retryBtn.addEventListener("click", async (event) => {
      event.stopPropagation();
      const res = await cb.rpc.retryTask(task.task_id);
      state.notice = res.error
        ? { tone: "danger", text: res.error }
        : { tone: "ok", text: `已重新触发任务 ${task.task_id}` };
      await cb.onRefresh();
    });
    actions.appendChild(retryBtn);

    if (task.worktree_path || task.thread_id) {
      const resumeBtn = el("button", "btn btn-sm", "Resume");
      resumeBtn.type = "button";
      resumeBtn.addEventListener("click", async (event) => {
        event.stopPropagation();
        const res = await cb.rpc.resumeTask(task.task_id);
        state.notice = res.error
          ? { tone: "danger", text: res.error }
          : { tone: "ok", text: `已在原工作树恢复 ${task.task_id}` };
        await cb.onRefresh();
      });
      actions.appendChild(resumeBtn);
    }
  }

  return card;
}

function renderGroupHeader(section: HTMLElement, label: string, count: number, tone: string): HTMLElement {
  const head = section.appendChild(el("div", `group-header tone-${tone}`));
  const title = head.appendChild(el("h2", "section-label", label));
  title.appendChild(el("span", "count-badge", count));
  return head;
}

export function renderDashboardView(
  root: HTMLElement,
  state: DashboardViewState,
  cb: DashboardCallbacks
): void {
  const restoreSelection = captureTaskSelection(root);
  root.replaceChildren();
  const payload = state.payload;

  // Header
  const header = root.appendChild(el("header", "top-bar"));
  const left = header.appendChild(el("div", "top-bar-left"));
  left.appendChild(el("span", "header-mark tone-info")).setAttribute("aria-hidden", "true");
  const titleWrap = left.appendChild(el("div", "title-wrap"));
  titleWrap.appendChild(el("h1", "top-title", "Ajia Harness 控制塔"));
  const daemonMeta = payload?.daemon
    ? `PID ${payload.daemon.pid ?? "-"} · ${payload.daemon.base_url || "Mode A"}`
    : payload?.mode || "";
  if (daemonMeta) titleWrap.appendChild(el("span", "muted small mono", daemonMeta));

  const right = header.appendChild(el("div", "top-bar-right"));
  const autoBtn = el("button", `btn btn-sm ${state.autoRefresh ? "active" : ""}`, state.autoRefresh ? "自动刷新: 开" : "自动刷新: 关");
  autoBtn.type = "button";
  autoBtn.setAttribute("aria-pressed", String(state.autoRefresh));
  autoBtn.addEventListener("click", () => {
    state.autoRefresh = !state.autoRefresh;
    cb.onRerender();
    if (state.autoRefresh) void cb.onRefresh();
  });
  right.appendChild(autoBtn);

  const pruneBtn = el("button", "btn btn-sm", "清理已结束");
  pruneBtn.type = "button";
  pruneBtn.disabled = state.busy || Boolean(payload?.daemon_unreachable);
  pruneBtn.addEventListener("click", async () => {
    state.busy = true;
    cb.onRerender();
    try {
      const res = await cb.rpc.pruneTasks();
      state.notice = res.error
        ? { tone: "danger", text: `清理失败：${res.error}` }
        : { tone: "ok", text: `已清理 ${res.pruned_count ?? 0} 个终态任务与工作树。` };
      await cb.onRefresh();
    } finally {
      state.busy = false;
      cb.onRerender();
    }
  });
  right.appendChild(pruneBtn);

  const refreshBtn = el("button", "btn btn-sm", "刷新");
  refreshBtn.type = "button";
  refreshBtn.addEventListener("click", () => void cb.onRefresh());
  right.appendChild(refreshBtn);

  if (state.notice) {
    root.appendChild(el("div", `alert ${state.notice.tone}`, state.notice.text));
  }

  if (payload?.daemon_unreachable) {
    const card = root.appendChild(el("section", "card"));
    card.appendChild(el("h2", "card-title", "Mode B 守护进程未运行"));
    card.appendChild(
      el(
        "p",
        "muted",
        `无法连接到 ${payload.daemon_url || "http://127.0.0.1:18923"}。请先启动守护进程后点击刷新：`
      )
    );
    card.appendChild(
      el("pre", "raw-pre", "python3 ctl.py daemon-start")
    );
    return;
  }

  if (payload?.error) {
    root.appendChild(el("div", "alert danger", payload.error));
    return;
  }

  const tasks = payload?.tasks || [];
  const counts = payload?.counts || {
    queued: 0,
    running: 0,
    waiting_for_approval: 0,
    completed: 0,
    failed: 0,
    cancelled: 0,
    total: tasks.length,
  };

  // Status filter bar
  const filterBar = root.appendChild(el("div", "filter-bar"));
  filterBar.setAttribute("role", "group");
  filterBar.setAttribute("aria-label", "按任务状态筛选");
  const filters: Array<[string, string, number]> = [
    ["all", "全部", counts.total],
    ["waiting_for_approval", "待定夺", counts.waiting_for_approval],
    ["running", "执行中", counts.running],
    ["queued", "排队中", counts.queued],
    ["completed", "已完成", counts.completed],
    ["failed", "失败", counts.failed],
    ["cancelled", "已取消", counts.cancelled],
  ];
  for (const [key, label, count] of filters) {
    const selected = state.filter === key;
    const tone = count > 0 && ["waiting_for_approval", "running", "queued"].includes(key)
      ? statusTone(key)
      : "muted";
    const btn = el("button", `chip-btn filter-chip tone-${tone}${selected ? " active" : ""}`, label);
    btn.appendChild(el("span", "count-badge", count));
    btn.type = "button";
    btn.setAttribute("aria-pressed", String(selected));
    btn.addEventListener("click", () => {
      state.filter = key;
      cb.onRerender();
    });
    filterBar.appendChild(btn);
  }

  const visible =
    state.filter === "all" ? tasks : tasks.filter((t) => t.status === state.filter);

  if (!visible.length) {
    root.appendChild(
      el("div", "card empty-box", state.filter === "all" ? "当前没有 CLI 任务。可在对话中派发 coder / reviewer 任务。" : "当前筛选条件下没有任务。")
    );
    return;
  }

  const waiting = visible.filter((t) => t.status === "waiting_for_approval");
  const active = visible.filter((t) => t.status === "running" || t.status === "queued");
  const finished = visible.filter(
    (t) => t.status !== "waiting_for_approval" && t.status !== "running" && t.status !== "queued"
  );

  if (waiting.length) {
    const sec = root.appendChild(el("section", "group-section"));
    renderGroupHeader(sec, "待你定夺", waiting.length, "warn");
    const grid = sec.appendChild(el("div", "task-grid"));
    for (const t of waiting) grid.appendChild(renderTaskCard(t, cb, state));
  }

  if (active.length) {
    const sec = root.appendChild(el("section", "group-section"));
    renderGroupHeader(sec, "进行中", active.length, "info");
    const grid = sec.appendChild(el("div", "task-grid"));
    for (const t of active) grid.appendChild(renderTaskCard(t, cb, state));
  }

  if (finished.length) {
    const sec = root.appendChild(el("section", "group-section"));
    const head = renderGroupHeader(sec, "历史记录", finished.length, "muted");
    const toggle = el("button", "btn btn-sm", state.showFinished ? "折叠" : "展开");
    toggle.type = "button";
    toggle.setAttribute("aria-expanded", String(state.showFinished));
    toggle.addEventListener("click", () => {
      state.showFinished = !state.showFinished;
      cb.onRerender();
    });
    head.appendChild(toggle);
    if (state.showFinished) {
      const grid = sec.appendChild(el("div", "task-grid"));
      for (const t of finished) grid.appendChild(renderTaskCard(t, cb, state));
    }
  }
  restoreSelection?.();
}
