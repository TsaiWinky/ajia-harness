import { getLocale, message, reviewSummaryLabels, t, translateActivitySummary, translateReviewSummary, translateTaskError } from "../i18n";
import * as icons from "../icons";
import { el, formatDateTime, formatFullDateTime, renderLocaleToggle, renderTaskProgress, statusTone, taskStatusLabel } from "../markdown";
import type { HarnessRpc } from "../rpc";
import type { DashboardPayload, TaskCounts, TaskRecord } from "../types";
import { appendCancelWarning, cancelTaskScope, renderCancelTask, type CancelTaskState } from "./cancel_task";
import {
  formatActivitySummary, renderPhaseClock, resolveApprovalReason, resolveExplicitEscalationReason, taskPhaseLabel,
} from "./observability";

export interface DashboardViewState {
  payload: DashboardPayload | null;
  filter: string;
  searchQuery: string;
  autoRefresh: boolean;
  showFinished: boolean;
  busy: boolean;
  cancel: CancelTaskState;
  notice: { tone: "ok" | "danger" | "warn"; text: () => string } | null;
}

export function createDashboardViewState(payload: DashboardPayload | null): DashboardViewState {
  return {
    payload,
    filter: "all",
    searchQuery: "",
    autoRefresh: true,
    showFinished: true,
    busy: false,
    cancel: { armed: null, pending: new Set() },
    notice: null,
  };
}

export interface DashboardCallbacks {
  rpc: HarnessRpc;
  onOpenTask: (taskId: string, approvalId?: string | null) => void;
  onRefresh: (afterDecision?: boolean) => Promise<void>;
  onRerender: () => void;
}

const TASK_SELECTION_FIELDS = ["card-title", "task-title-chevron", "task-title-row", "task-id", "task-excerpt", "history-main"];
const TASK_CARD_CONTROLS = "button, a, input, textarea, select, label, [role='button']";
const HISTORY_DATE_LABELS = ["today", "yesterday", "earlier"] as const;
const STATUS_FILTERS = [
  ["all", "all"],
  ["waiting_for_approval", "needsReview"],
  ["running", "runningFilter"],
  ["completed", "completed"],
  ["failed", "failed"],
  ["cancelled", "cancelled"],
] as const;

type DashboardTask = TaskRecord & { title?: string };

let searchShortcutBound = false;
let shortcutSearchInput: HTMLInputElement | null = null;

function bindSearchShortcut(): void {
  if (searchShortcutBound) return;
  searchShortcutBound = true;
  document.addEventListener("keydown", (event) => {
    if (event.key !== "/" || event.defaultPrevented || event.isComposing || event.ctrlKey || event.metaKey || event.altKey) return;
    const focused = document.activeElement as HTMLElement | null;
    if (focused?.isContentEditable || focused?.closest("input, textarea, select")) return;
    const input = document.querySelector<HTMLInputElement>(".search-input");
    if (!input?.getClientRects().length || window.getComputedStyle(input).visibility !== "visible") return;
    event.preventDefault();
    if (!input.value) {
      shortcutSearchInput = input;
      requestAnimationFrame(() => {
        if (shortcutSearchInput === input) shortcutSearchInput = null;
      });
    }
    input.focus();
  });
}

function isInProgress(status: string): boolean {
  return status === "running" || status === "queued";
}

function getTaskPreview(task: DashboardTask) {
  const running = isInProgress(task.status);
  const liveCli = running && task.kind === "cli_exec";
  const reason = task.status === "waiting_for_approval" ? resolveApprovalReason(task, task.approval) : null;
  const currentAction = liveCli ? task.live_activity?.current_action : null;
  const latest = task.live_activity?.recent?.at(-1);
  const actionSummary = latest && latest.summary === currentAction ? formatActivitySummary(latest, task.worktree_path) : currentAction;
  const prompt = task.cli_spec?.prompt;
  const promptSummary = prompt && prompt.trim() !== reason?.text ? prompt : "";
  const summary = actionSummary || resolveExplicitEscalationReason(task, task.approval) ||
    task.error || task.final_message || promptSummary;
  const excerpt = reason && summary.trim() === reason.text
    ? [task.final_message, promptSummary].find((text) => text?.trim() && text.trim() !== reason.text)
    : summary;
  const historySummary = !running && task.status !== "waiting_for_approval" && excerpt
    ? cleanHistoryExcerpt(excerpt, task) : "";
  return { running, liveCli, reason, currentAction, excerpt, historySummary };
}

function cleanHistoryExcerpt(text: string, task: DashboardTask): string {
  const excerpt = text
    .replace(/^[ \t]*\|?[ \t]*:?-{3,}:?[ \t]*(?:\|[ \t]*:?-{3,}:?[ \t]*)*\|?[ \t]*$/gm, "")
    .replace(/^[ \t]*(?:#{1,6}|[-+*>]|\d+[.)])[ \t]+/gm, "")
    .replace(/!?\[([^\[\]\r\n]+)\]\((?:<[^>\r\n]+>|(?:[^()\r\n]|\([^()\r\n]*\))*)\)/g, "$1")
    .replace(/\*\*|__|`/g, "")
    .replace(/\\?\|/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  if (text !== task.final_message || historyBadgeType(task, task.title || task.label || "") !== "review") {
    const display = translateTaskError(excerpt, "history");
    return getLocale() === "en" ? translateReviewSummary(display) : display;
  }
  const latest = task.rounds?.at(-1);
  const review = latest ? latest.ai_review : task.ai_review;
  const structured = review ? reviewSummaryLabels(review) : "";
  const localized = translateReviewSummary(excerpt);
  return localized === excerpt && structured ? [structured, excerpt].filter(Boolean).join(" · ") : localized;
}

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
  task: DashboardTask,
  preview: ReturnType<typeof getTaskPreview>,
  cb: DashboardCallbacks,
  state: DashboardViewState
): HTMLElement {
  const tone = task.status === "cancelled" ? "muted" : statusTone(task.status);
  const { running, liveCli, reason, currentAction, excerpt, historySummary } = preview;
  const history = !running && task.status !== "waiting_for_approval";
  const titleText = task.title || task.label || task.task_id;
  const openTask = () => cb.onOpenTask(task.task_id, task.approval?.approval_id ?? null);
  const hasModifiers = (event: MouseEvent | KeyboardEvent) =>
    event.metaKey || event.ctrlKey || event.shiftKey || event.altKey;
  const ignoreClick = (event: MouseEvent) =>
    window.getSelection?.()?.toString() || hasModifiers(event) || event.button !== 0;
  const layout = history ? "history-row" : "card is-focus";
  const card = el("article", `${layout} task-card card-clickable tone-${tone}`);
  card.dataset.taskId = task.task_id;
  card.dataset.dashboardFocus = `task-${task.task_id}`;
  card.setAttribute("role", "link");
  card.setAttribute("tabindex", "0");
  const destination = task.status === "waiting_for_approval" ? t("openBrief") : t("openTask");
  card.setAttribute("aria-label", t("taskDestination", { destination, title: titleText }));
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

  if (history) {
    const statusIcon = task.status === "completed" ? icons.checkCircle : task.status === "failed" ? icons.xCircle
      : task.status === "cancelled" ? icons.slashCircle : icons.infoCircle;
    const status = card.appendChild(el("span", "history-status"));
    status.setAttribute("role", "img");
    status.setAttribute("aria-label", taskStatusLabel(task.status));
    status.title = taskStatusLabel(task.status);
    status.appendChild(statusIcon());
  }

  const main = history
    ? card.appendChild(el("div", "history-main"))
    : card.appendChild(el("div", "task-card-head")).appendChild(el("div", "task-title-row"));
  const commit = icons.parseCommitTitle(titleText);
  const type = commit?.type ?? (history ? historyBadgeType(task, titleText) : null);
  if (type) {
    const badge = main.appendChild(el("span", `ctype ${type}`, type));
    if (commit?.scope) badge.title = `${type}(${commit.scope})`;
  }
  const heading = main.appendChild(el("h3", "card-title", commit?.subject ?? titleText));
  heading.title = titleText;
  const time = el("span", "task-meta-time mono", formatDateTime(task.created_at));
  time.title = formatFullDateTime(task.created_at);

  if (history) {
    if (historySummary) main.appendChild(el("p", "task-excerpt", historySummary));
    appendRecoveryActions(card, task, cb, state);
    const meta = card.appendChild(el("div", "history-meta"));
    const fileCount = task.approval?.changed_files?.length ?? task.rounds?.at(-1)?.changed_files?.length ?? 0;
    if (fileCount > 0) meta.appendChild(el("span", "pill muted history-files",
      fileCount === 1 ? t("oneFile") : t("files", { count: fileCount })));
    meta.appendChild(time);
    return card;
  }

  main.appendChild(el("span", "task-title-chevron")).appendChild(icons.chevronRight());
  const subrow = card.appendChild(el("div", "task-card-subrow"));
  subrow.appendChild(el("span", `pill status-pill ${tone}${running ? " is-live" : ""}`,
    liveCli ? taskPhaseLabel(task) : taskStatusLabel(task.status)));
  const clock = liveCli ? renderPhaseClock(task.live_activity?.phase_started_at) : null;
  if (clock) subrow.appendChild(clock);
  if (titleText !== task.task_id) {
    subrow.appendChild(el("span", "task-id mono", task.task_id)).title = task.task_id;
  }
  subrow.appendChild(time);

  if (reason) {
    const manual = reason.kind === "manual";
    const bar = card.appendChild(el("div", `task-escalation-reason ${manual ? "is-manual" : "tone-warn"}`));
    bar.title = `${reason.label}${reason.text}`;
    bar.appendChild(el("span", "task-escalation-icon")).appendChild(manual ? icons.infoCircle() : icons.alertTriangle());
    const message = bar.appendChild(el("span", "task-escalation-text"));
    message.appendChild(el("strong", "", reason.label));
    message.appendChild(document.createTextNode(reason.text));
  }

  if (running && !liveCli) card.appendChild(renderTaskProgress(task.status, task.progress));

  if (excerpt) {
    const display = currentAction ? translateActivitySummary(excerpt) : excerpt;
    const summary = card.appendChild(el("p", currentAction ? "task-excerpt live-action" : "task-excerpt", display));
    if (currentAction && excerpt !== currentAction) summary.title = translateActivitySummary(currentAction);
  }

  if (running) {
    const action = card.appendChild(el("div", "task-card-actions cancel-task-action"));
    const stop = action.appendChild(renderCancelTask(task, state.cancel, {
      ...cb,
      onFeedback: (tone, text) => { state.notice = { tone, text }; },
    }, true));
    stop.dataset.dashboardFocus = `cancel-${task.task_id}`;
    if (state.cancel.armed === cancelTaskScope(task)) {
      appendCancelWarning(action, stop, `cancel-warning-${task.task_id}`);
    }
  }

  return card;
}

function historyBadgeType(task: DashboardTask, title: string): string {
  const role = task.cli_spec?.role;
  const text = title.trimStart();
  if (role === "reviewer" || /^(?:review:|reviewer)/i.test(text)) return "review";
  if (role === "researcher" || /^research/i.test(text)) return "research";
  return "task";
}

function renderHistoryRows(
  list: HTMLElement, records: Array<{ task: DashboardTask; preview: ReturnType<typeof getTaskPreview> }>,
  cb: DashboardCallbacks, state: DashboardViewState,
): void {
  const now = new Date();
  const today = now.toDateString();
  const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1).toDateString();
  const groups = HISTORY_DATE_LABELS.map((): typeof records => []);
  for (const record of records) {
    const ts = record.task.created_at;
    const date = typeof ts === "number" ? new Date(ts * 1000).toDateString() : "";
    groups[date === today ? 0 : date === yesterday ? 1 : 2].push(record);
  }
  const showDividers = groups.filter((group) => group.length).length > 1;
  for (const [index, group] of groups.entries()) {
    if (!group.length) continue;
    if (showDividers) list.appendChild(el("div", "history-date-divider", t(HISTORY_DATE_LABELS[index])));
    for (const { task, preview } of group) list.appendChild(renderTaskCard(task, preview, cb, state));
  }
}

function appendRecoveryActions(card: HTMLElement, task: DashboardTask, cb: DashboardCallbacks, state: DashboardViewState) {
  if ((task.status === "failed" || task.status === "cancelled") && task.kind === "cli_exec") {
    const actions = card.appendChild(el("div", "task-card-actions"));
    const retryBtn = el("button", "btn btn-xs dashboard-action", t("retryTask"));
    retryBtn.type = "button";
    retryBtn.dataset.dashboardFocus = `retry-${task.task_id}`;
    retryBtn.appendChild(icons.rotateCcw());
    retryBtn.addEventListener("click", async (event) => {
      event.stopPropagation();
      const { error } = await cb.rpc.retryTask(task.task_id);
      state.notice = error
        ? { tone: "danger", text: () => translateTaskError(error) }
        : { tone: "ok", text: message("retriedTask", { taskId: task.task_id }) };
      await cb.onRefresh();
    });
    actions.appendChild(retryBtn);

    if (task.worktree_path || task.thread_id) {
      const resumeBtn = el("button", "btn btn-xs dashboard-action", t("resumeTask"));
      resumeBtn.type = "button";
      resumeBtn.dataset.dashboardFocus = `resume-${task.task_id}`;
      resumeBtn.appendChild(icons.play());
      resumeBtn.addEventListener("click", async (event) => {
        event.stopPropagation();
        const { error } = await cb.rpc.resumeTask(task.task_id);
        state.notice = error
          ? { tone: "danger", text: () => translateTaskError(error) }
          : { tone: "ok", text: message("resumedTask", { taskId: task.task_id }) };
        await cb.onRefresh();
      });
      actions.appendChild(resumeBtn);
    }
  }
}

function renderGroupHeader(section: HTMLElement, label: string, count: number, tone: string): HTMLElement {
  const head = section.appendChild(el("div", `group-header tone-${tone}`));
  const title = head.appendChild(el("h2", "section-label", label));
  title.appendChild(el("span", "group-count", ` · ${count}`));
  return head;
}

function appendNotice(root: HTMLElement, state: DashboardViewState, refresh: HTMLButtonElement) {
  const notice = state.notice;
  if (!notice) return;
  const toast = root.appendChild(el("div", `toast-banner tone-${notice.tone}`));
  const feedback = toast.appendChild(el("div", "toast-message"));
  feedback.setAttribute("role", notice.tone === "danger" ? "alert" : "status");
  feedback.appendChild(notice.tone === "ok" ? icons.checkCircle() : icons.alertTriangle());
  feedback.appendChild(el("span", "", notice.text()));
  const dismiss = toast.appendChild(el("button", "btn btn-sm dashboard-action toast-dismiss"));
  dismiss.type = "button";
  dismiss.dataset.dashboardFocus = "dismiss-notice";
  dismiss.title = t("dismissNotice");
  dismiss.setAttribute("aria-label", t("dismissNotice"));
  dismiss.appendChild(icons.close());
  dismiss.addEventListener("click", () => {
    state.notice = null;
    if (document.activeElement === dismiss) refresh.focus({ preventScroll: true });
    toast.remove();
  });
}

export function renderDashboardView(
  root: HTMLElement,
  state: DashboardViewState,
  cb: DashboardCallbacks
): void {
  const restoreSelection = captureTaskSelection(root);
  const focused = document.activeElement as HTMLElement | null;
  const focusKey = focused?.dataset?.dashboardFocus;
  const focusedSearch = focusKey === "search" ? focused as HTMLInputElement : null;
  // A poll can wait for the input method to commit its text before replacing the field.
  if (focusedSearch?.dataset.composing === "true") return;
  const selectionStart = focusedSearch?.selectionStart;
  const selectionEnd = focusedSearch?.selectionEnd;
  const selectionDirection = focusedSearch?.selectionDirection ?? undefined;
  root.replaceChildren();
  const payload = state.payload;

  const header = root.appendChild(el("header", "top-bar dashboard-header"));
  const left = header.appendChild(el("div", "top-bar-left"));
  const logo = left.appendChild(el("img", "brand-logo"));
  logo.src = icons.logoDataUrl;
  logo.alt = "Ajia Harness";
  const brand = left.appendChild(el("div", "dashboard-brand"));
  brand.appendChild(el("h1", "top-title", "Ajia Harness"));
  const online = Boolean(payload && !payload.daemon_conflict && !payload.daemon_unreachable && !payload.error);
  const daemonLabel = payload?.daemon_conflict ? t("daemonConflict") : online ? t("daemonOnline") : t("daemonOffline");
  const daemon = brand.appendChild(el("span", `daemon-pill ${online ? "is-online" : "is-offline"}`, daemonLabel));
  daemon.title = payload?.daemon
    ? `PID ${payload.daemon.pid ?? "-"} · ${payload.daemon.base_url || "Mode A"}`
    : payload?.daemon_url || payload?.mode || "";

  const right = header.appendChild(el("div", "top-bar-right"));
  const pruneBtn = el("button", "btn btn-sm dashboard-action prune-action", t("prune"));
  pruneBtn.type = "button";
  pruneBtn.dataset.dashboardFocus = "prune";
  pruneBtn.appendChild(icons.trash());
  pruneBtn.disabled = state.busy || Boolean(payload?.daemon_unreachable || payload?.daemon_conflict);
  pruneBtn.addEventListener("click", async () => {
    state.busy = true;
    cb.onRerender();
    try {
      const res = await cb.rpc.pruneTasks();
      const { error, pruned_count: count = 0 } = res;
      state.notice = error
        ? { tone: "danger", text: () => t("pruneError", { error: translateTaskError(error) }) }
        : { tone: "ok", text: count === 1 ? message("prunedOneTask") : message("prunedTasks", { count }) };
      await cb.onRefresh();
    } finally {
      state.busy = false;
      cb.onRerender();
    }
  });
  right.appendChild(pruneBtn);

  const autoBtn = el("button", "btn btn-sm dashboard-action auto-refresh", t("liveSync"));
  autoBtn.type = "button";
  autoBtn.dataset.dashboardFocus = "auto-refresh";
  autoBtn.title = state.autoRefresh ? t("liveSyncOn") : t("liveSyncOff");
  autoBtn.setAttribute("aria-pressed", String(state.autoRefresh));
  autoBtn.addEventListener("click", () => {
    state.autoRefresh = !state.autoRefresh;
    cb.onRerender();
    if (state.autoRefresh) void cb.onRefresh();
  });
  right.appendChild(autoBtn);

  const refreshBtn = el("button", "btn btn-sm dashboard-action refresh-action");
  refreshBtn.type = "button";
  refreshBtn.dataset.dashboardFocus = "refresh";
  refreshBtn.title = t("refresh");
  refreshBtn.setAttribute("aria-label", t("refresh"));
  refreshBtn.appendChild(icons.refresh());
  refreshBtn.addEventListener("click", () => void cb.onRefresh());
  right.appendChild(refreshBtn);
  const localeToggle = right.appendChild(renderLocaleToggle(cb.onRerender));
  localeToggle.dataset.dashboardFocus = "locale";

  if (payload?.daemon_conflict) {
    const card = root.appendChild(el("section", "card"));
    card.appendChild(el("h2", "card-title", t("daemonConflictTitle")));
    if (payload.error) card.appendChild(el("p", "", translateTaskError(payload.error)));
    card.appendChild(el("p", "muted", t("daemonRefresh")));
    card.appendChild(el("pre", "raw-pre", "python3 ctl.py daemon-stop\npython3 ctl.py daemon-start"));
  } else if (payload?.daemon_unreachable) {
    const card = root.appendChild(el("section", "card"));
    card.appendChild(el("h2", "card-title", t("daemonNotRunning")));
    card.appendChild(
      el(
        "p",
        "muted",
        t("daemonUnreachable", { url: payload.daemon_url || "http://127.0.0.1:18923" })
      )
    );
    card.appendChild(
      el("pre", "raw-pre", "python3 ctl.py daemon-start")
    );
  } else if (payload?.error) {
    root.appendChild(el("div", "alert danger", translateTaskError(payload.error)));
  } else {
    renderTaskFilters(root, state, cb);
  }
  appendNotice(root, state, refreshBtn);

  if (focusKey) {
    const target = Array.from(root.querySelectorAll<HTMLElement>("[data-dashboard-focus]"))
      .find((node) => node.dataset.dashboardFocus === focusKey);
    target?.focus({ preventScroll: true });
    if (target && selectionStart != null && selectionEnd != null) {
      (target as HTMLInputElement).setSelectionRange(selectionStart, selectionEnd, selectionDirection);
    }
  }
  restoreSelection?.();
}

function renderTaskFilters(root: HTMLElement, state: DashboardViewState, cb: DashboardCallbacks) {
  const tasks: DashboardTask[] = state.payload?.tasks ?? [];
  if (state.cancel.armed && !tasks.some((task) =>
    isInProgress(task.status) && cancelTaskScope(task) === state.cancel.armed)) state.cancel.armed = null;
  const counts = state.payload?.counts;
  const filters = root.appendChild(el("div", "dashboard-filters"));
  const segments = filters.appendChild(el("div", "seg-tabs"));
  segments.setAttribute("role", "group");
  segments.setAttribute("aria-label", t("statusFilters"));
  const searchWrap = filters.appendChild(el("div", "search-wrap"));
  searchWrap.appendChild(icons.search());
  const searchInput = searchWrap.appendChild(el("input", "search-input"));
  searchInput.type = "search";
  searchInput.dataset.dashboardFocus = "search";
  searchInput.placeholder = t("searchPlaceholder");
  searchInput.setAttribute("aria-label", t("searchLabel"));
  searchInput.setAttribute("aria-keyshortcuts", "/");
  searchInput.value = state.searchQuery;
  searchWrap.appendChild(el("kbd", "search-kbd", "/")).setAttribute("aria-hidden", "true");
  bindSearchShortcut();
  const updateSearch = () => {
    state.searchQuery = searchInput.value;
    cb.onRerender();
  };
  searchInput.addEventListener("input", (event) => {
    const { isComposing, inputType } = event as InputEvent;
    const fromShortcut = shortcutSearchInput === searchInput;
    if (fromShortcut) shortcutSearchInput = null;
    if (isComposing || searchInput.dataset.composing === "true") return;
    if (fromShortcut && searchInput.value === "/" && (!inputType || inputType === "insertText")) {
      searchInput.value = "";
      return;
    }
    updateSearch();
  });
  searchInput.addEventListener("keydown", (event) => {
    if (shortcutSearchInput === searchInput) shortcutSearchInput = null;
    if (event.key !== "Escape" || event.isComposing || searchInput.dataset.composing === "true") return;
    event.preventDefault();
    if (searchInput.value) {
      searchInput.value = "";
      updateSearch();
    } else {
      searchInput.blur();
    }
  });
  searchInput.addEventListener("compositionstart", () => { searchInput.dataset.composing = "true"; });
  searchInput.addEventListener("compositionend", () => {
    delete searchInput.dataset.composing;
    window.setTimeout(() => {
      if (searchInput.isConnected) updateSearch();
    }, 0);
  });

  const countStatus = (status: Exclude<keyof TaskCounts, "total">) =>
    counts?.[status] ?? tasks.filter((task) => task.status === status).length;
  for (const [key, label] of STATUS_FILTERS) {
    const count = key === "all" ? counts?.total ?? tasks.length
      : key === "running" ? countStatus("running") + countStatus("queued") : countStatus(key);
    if ((key === "failed" || key === "cancelled") && count === 0 && state.filter !== key) continue;
    const btn = segments.appendChild(el("button", "seg-tab", t(label)));
    const tone = count > 0 && key === "waiting_for_approval" ? " tone-warn"
      : count > 0 && key === "running" ? " tone-info" : "";
    btn.appendChild(el("span", `seg-count${tone}`, count));
    btn.type = "button";
    btn.dataset.dashboardFocus = `filter-${key}`;
    btn.setAttribute("aria-pressed", String(state.filter === key));
    btn.addEventListener("click", () => {
      state.filter = key;
      cb.onRerender();
    });
  }

  const query = state.searchQuery.trim().toLowerCase();
  const visible = tasks.filter((task) => state.filter === "all" ||
    (state.filter === "running" ? isInProgress(task.status) : task.status === state.filter))
    .map((task) => ({ task, preview: getTaskPreview(task) }))
    .filter(({ task, preview }) => !query || [task.title, task.label, task.task_id, preview.excerpt,
      preview.historySummary, preview.currentAction, preview.reason?.text,
      preview.currentAction && preview.excerpt ? translateActivitySummary(preview.excerpt) : ""
    ].some((field) => field?.toLowerCase().includes(query)));

  if (!visible.length) {
    const filtered = tasks.length > 0 && (state.filter !== "all" || Boolean(query));
    const empty = root.appendChild(el("div", "card empty-box dashboard-empty"));
    const message = filtered ? t("noMatchingTasks") : t("noTasks");
    empty.appendChild(el("div", "", message)).setAttribute("role", "status");
    if (filtered) {
      const clear = empty.appendChild(el("button", "btn btn-sm", t("clearFilters")));
      clear.type = "button";
      clear.dataset.dashboardFocus = "clear-filters";
      clear.addEventListener("click", () => {
        state.filter = "all";
        state.searchQuery = "";
        cb.onRerender();
        document.querySelector<HTMLInputElement>(".search-input")?.focus({ preventScroll: true });
      });
    }
    return;
  }

  const waiting = visible.filter(({ task }) => task.status === "waiting_for_approval");
  const active = visible.filter(({ preview }) => preview.running);
  const finished = visible.filter(({ task, preview }) => task.status !== "waiting_for_approval" && !preview.running);

  for (const [label, tone, records] of [[t("awaitingYourReview"), "warn", waiting], [t("runningFilter"), "info", active]] as const) {
    if (!records.length) continue;
    const sec = root.appendChild(el("section", "group-section"));
    renderGroupHeader(sec, label, records.length, tone);
    const grid = sec.appendChild(el("div", "task-grid"));
    for (const { task, preview } of records) grid.appendChild(renderTaskCard(task, preview, cb, state));
  }

  if (finished.length) {
    const sec = root.appendChild(el("section", "group-section"));
    const head = renderGroupHeader(sec, t("history"), finished.length, "muted");
    const toggle = head.appendChild(el("button", "btn btn-sm dashboard-action", state.showFinished ? t("collapse") : t("expand")));
    toggle.type = "button";
    toggle.dataset.dashboardFocus = "history-toggle";
    toggle.setAttribute("aria-controls", "dashboard-history");
    toggle.setAttribute("aria-expanded", String(state.showFinished));
    toggle.addEventListener("click", () => {
      state.showFinished = !state.showFinished;
      cb.onRerender();
    });
    const list = sec.appendChild(el("div", "history-list"));
    list.id = "dashboard-history";
    list.hidden = !state.showFinished;
    if (state.showFinished) renderHistoryRows(list, finished, cb, state);
  }
}
