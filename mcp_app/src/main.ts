import {
  App,
  McpUiToolCancelledNotificationSchema,
  McpUiToolInputNotificationSchema,
  McpUiToolInputPartialNotificationSchema,
  McpUiToolResultNotificationSchema,
  applyDocumentTheme,
  applyHostStyleVariables,
  type McpUiHostContext,
} from "@modelcontextprotocol/ext-apps";
import { HostBridge } from "./host";
import { getLocale, initLocale, message, parseLocale, syncServerLocale, t, translateTaskError, type Locale } from "./i18n";
import { el, formatDuration } from "./markdown";
import { HttpDaemonRpc, isRecord, McpAppRpc, type HarnessRpc } from "./rpc";
import type { BriefPayload, DashboardPayload, TaskRecord } from "./types";
import {
  approvalRemaining,
  createBriefViewState,
  renderBriefView,
  renderInlineTaskStatus,
  type BriefViewState,
} from "./views/brief";
import {
  createDashboardViewState,
  renderDashboardView,
  type DashboardViewState,
} from "./views/dashboard";
import { updatePhaseClocks } from "./views/observability";

function isStandaloneWebRuntime(): boolean {
  const meta = document.querySelector?.('meta[name="ajia-harness-runtime"]');
  if (meta?.getAttribute?.("content") === "web") return true;
  if (document.getElementById?.("ajia-web-bootstrap")) return true;
  const proto = window.location?.protocol;
  return Boolean(
    (proto === "http:" || proto === "https:") &&
    (!window.parent || window.parent === window)
  );
}

function readWebBootstrap(): Record<string, unknown> | null {
  const node = document.getElementById?.("ajia-web-bootstrap");
  const raw = node?.textContent?.trim();
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? (parsed as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

function readWebRoute(): { taskId: string | null; approvalId: string | null } {
  const params = new URLSearchParams(window.location?.search || "");
  const taskId = params.get("task_id")?.trim() || null;
  const approvalId = params.get("approval_id")?.trim() || null;
  return { taskId, approvalId };
}

function buildWebBriefUrl(taskId: string, approvalId?: string | null): string {
  const params = new URLSearchParams({ task_id: taskId });
  if (approvalId) {
    params.set("approval_id", approvalId);
    return `/approve?${params.toString()}`;
  }
  return `/?${params.toString()}`;
}

const standaloneWeb = isStandaloneWebRuntime();
const root = document.getElementById("app-root")!;
const app = standaloneWeb ? null : new App({ name: "Ajia Harness", version: "0.3.6" }, {});
const appRpc = app ? new McpAppRpc(app) : null;
const rpc: HarnessRpc = appRpc ?? new HttpDaemonRpc();
const host = new HostBridge(app);
function syncWebUrl(nextUrl: string, replace = false): void {
  if (!standaloneWeb || !window.history) return;
  const current = `${window.location?.pathname || "/"}${window.location?.search || ""}`;
  if (current === nextUrl) return;
  try {
    if (replace) window.history.replaceState?.(null, "", nextUrl);
    else window.history.pushState?.(null, "", nextUrl);
  } catch {
    // Ignore history restrictions
  }
}

function syncDocumentTitle(): void {
  if ((mode === "brief" || mode === "inline-status") && briefState) {
    const label = briefState.payload?.task?.label || briefState.taskId;
    document.title = label ? `${label} · Ajia Harness` : t("brandBrief");
    return;
  }
  const pending = dashboardState.payload?.counts?.waiting_for_approval ?? 0;
  document.title = pending === 1 ? t("brandDashboardOnePending")
    : pending > 1 ? t("brandDashboardPending", { count: pending }) : t("brandDashboard");
}

type ViewMode = "dashboard" | "brief" | "inline-status" | "waiting" | "cancelled";
type ToolCallId = string | number;

let mode: ViewMode = "dashboard";
let dashboardState: DashboardViewState = createDashboardViewState(null);
let briefState: BriefViewState | null = null;
let toolTaskId: string | null = null;
let confirmedToolTask: { id: string | null; hasCallId: boolean; tentative: boolean } | null = null;
let activeToolCallId: ToolCallId | null = null;
const cancelledToolCallIds = new Map<ToolCallId | null, string | null>();
const cancelledTaskIds = new Set<string>();
const previousToolCallIds = new Set<ToolCallId>();
const pendingToolNotifications = new Map<ToolCallId, Array<() => void>>();
const pendingCancelledTaskResults = new Map<string, () => void>();
let isWaitTool = false;
let hasCompleteToolMessage = false;
let toolResultForCall: { taskId: string | null } | null = null;
let connected = false;
let dashboardFallbackTimer: number | null = null;
let pollTimer: number | null = null;
let displayTimer: number | null = null;
let refreshRequest: symbol | null = null;
let loadingLabel: (() => string) | null = null;

type LocaleReadToken = { canSync: boolean; gen: number };
let localeMutationGen = 0;
let savingLocale = false;
let queuedLocale: Locale | null = null;
let localeSyncFailed = false;
let lastConfirmedServerLocale: Locale | undefined;

function captureLocaleReadToken(): LocaleReadToken {
  return {
    canSync: !savingLocale && queuedLocale === null && !localeSyncFailed,
    gen: localeMutationGen,
  };
}

function applyPayloadLocale(raw: Record<string, unknown>, token?: LocaleReadToken): boolean {
  const prefs = raw.ui_preferences;
  if (!prefs || typeof prefs !== "object") return false;
  const incoming = parseLocale((prefs as Record<string, unknown>).locale);
  if (!incoming) return false;
  if (savingLocale || queuedLocale !== null || localeSyncFailed) return false;
  if (token && (!token.canSync || token.gen !== localeMutationGen)) return false;
  if (incoming === lastConfirmedServerLocale && getLocale() === incoming) return false;
  lastConfirmedServerLocale = incoming;
  const prev = getLocale();
  return syncServerLocale(incoming) !== prev;
}

function persistLocale(next: Locale): void {
  localeMutationGen += 1;
  localeSyncFailed = false;
  queuedLocale = next;
  if (savingLocale) return;
  void flushLocaleSaves();
}

async function flushLocaleSaves(): Promise<void> {
  savingLocale = true;
  try {
    while (queuedLocale !== null) {
      const target = queuedLocale;
      queuedLocale = null;
      const gen = localeMutationGen;
      try {
        const res = await rpc.setUiPreferences({ locale: target });
        if (res.ok === false || res.error) {
          if (localeMutationGen === gen) localeSyncFailed = true;
        } else {
          const confirmed = parseLocale(res.ui_preferences?.locale) ?? target;
          if (localeMutationGen === gen) {
            lastConfirmedServerLocale = confirmed;
            localeSyncFailed = false;
            syncServerLocale(confirmed);
          }
        }
      } catch {
        if (localeMutationGen === gen) localeSyncFailed = true;
      } finally {
        localeMutationGen += 1;
      }
    }
  } finally {
    savingLocale = false;
  }
}

function showLoading(label: () => string): void {
  loadingLabel = label;
  const loader = el("div", "loading-shell", label());
  loader.setAttribute("role", "status");
  root.replaceChildren(loader);
  syncDocumentTitle();
}

function applyHostContext(ctx: McpUiHostContext | undefined) {
  if (!ctx) return;
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  if (ctx.locale && getLocale() !== initLocale(ctx.locale)) {
    if (loadingLabel) showLoading(loadingLabel);
    else render();
  }
  if (ctx.toolInfo) {
    const callId = ctx.toolInfo.id;
    if (callId != null && (cancelledToolCallIds.has(callId) || previousToolCallIds.has(callId))) return;
    const reset = callId != null && selectToolCall(callId);
    const toolName = ctx.toolInfo.tool.name;
    isWaitTool = toolName === "wait_cli_task";
    if ((isWaitTool || toolName === "open_harness_ui") &&
        !hasCompleteToolMessage && mode === "dashboard" && !briefState) {
      showWaiting(toolTaskId);
    } else if (reset) {
      render();
      scheduleDashboardFallback();
    }
    if (callId != null) {
      const notifications = pendingToolNotifications.get(callId);
      pendingToolNotifications.delete(callId);
      for (const notify of notifications ?? []) notify();
    }
  }
}

function stopTimers() {
  if (pollTimer !== null) {
    window.clearInterval(pollTimer);
    pollTimer = null;
  }
  if (displayTimer !== null) {
    window.clearInterval(displayTimer);
    displayTimer = null;
  }
}

function clearDashboardFallback() {
  if (dashboardFallbackTimer === null) return;
  window.clearTimeout(dashboardFallbackTimer);
  dashboardFallbackTimer = null;
}

function canLoadDashboardFallback(): boolean {
  return mode === "dashboard" && !isWaitTool && !toolTaskId && !dashboardState.payload && !briefState;
}

function scheduleDashboardFallback() {
  if (!connected || dashboardFallbackTimer !== null || !canLoadDashboardFallback()) return;
  dashboardFallbackTimer = window.setTimeout(() => {
    dashboardFallbackTimer = null;
    if (canLoadDashboardFallback()) void refreshDashboard(false);
  }, 150);
}

let listPosition: { id: string; top: number } | null = null;

function openTask(taskId: string, approvalId?: string | null) {
  if (mode === "dashboard") {
    listPosition = { id: taskId, top: window.scrollY };
    dashboardState.confirmPrune = false;
    dashboardState.cancel.armed = null;
  }
  switchView("brief");
  briefState = createBriefViewState(taskId, null, false);
  syncWebUrl(buildWebBriefUrl(taskId, approvalId));
  showLoading(message("loadingBrief", { taskId }));
  window.scrollTo?.(0, 0);
  void refreshBrief(true, approvalId);
}

function switchView(next: ViewMode) {
  mode = next;
  // A refresh belongs to the view that started it.
  refreshRequest = null;
  clearDashboardFallback();
  stopTimers();
}

function selectToolCall(callId: ToolCallId): boolean {
  if (activeToolCallId === callId) return false;
  const reset = activeToolCallId !== null || cancelledToolCallIds.has(null);
  if (activeToolCallId !== null) previousToolCallIds.add(activeToolCallId);
  activeToolCallId = callId;
  pendingCancelledTaskResults.clear();
  if (reset) {
    hasCompleteToolMessage = false;
    toolResultForCall = null;
    isWaitTool = false;
    toolTaskId = null;
    confirmedToolTask = null;
    briefState = null;
    dashboardState = createDashboardViewState(null);
    switchView("dashboard");
  }
  return reset;
}

function readToolCallId(params: Record<string, unknown>): ToolCallId | null {
  const meta = params._meta as Record<string, unknown> | undefined;
  return [params.id, meta?.toolCallId, meta?.callId].find(
    (id): id is ToolCallId => typeof id === "string" || typeof id === "number"
  ) ?? null;
}

function routeToolNotification(
  callId: ToolCallId | null, taskId: string | null, handle: () => void, { partial = false } = {},
) {
  const targetCallId = callId ?? activeToolCallId;
  if (cancelledToolCallIds.has(targetCallId)) {
    // A call cancelled before its input may first identify its task in a late message.
    if (taskId && cancelledToolCallIds.get(targetCallId) === null) {
      if (!partial) cancelledToolCallIds.set(targetCallId, taskId);
      cancelledTaskIds.add(taskId);
    }
    return;
  }
  if (callId !== null && callId !== activeToolCallId) {
    if (previousToolCallIds.has(callId)) return;
    if (activeToolCallId !== null || cancelledToolCallIds.has(null)) {
      const pending = pendingToolNotifications.get(callId) ?? [];
      pending.push(() => routeToolNotification(callId, taskId, handle, { partial }));
      pendingToolNotifications.set(callId, pending);
      return;
    }
    selectToolCall(callId);
  }
  handle();
}

function showWaiting(taskId: string | null) {
  toolTaskId = taskId;
  switchView("waiting");
  render();
}

function readTaskId(args?: Record<string, unknown>): string | null {
  return typeof args?.task_id === "string" ? args.task_id.trim() || null : null;
}

function confirmToolTask(taskId: string | null, callId: ToolCallId | null): boolean {
  const current = confirmedToolTask;
  if (activeToolCallId !== null && current && current.id !== taskId) {
    const replacesTentativeTask = current.tentative && (taskId === null || !cancelledTaskIds.has(taskId));
    if (current.hasCallId || (callId === null && !replacesTentativeTask)) return false;
  }
  const hasCallId = callId !== null || (current?.id === taskId && current.hasCallId);
  // A cancelled call with no task ID can account for the first untagged target only.
  const tentative = taskId !== null && !hasCallId && (current?.id === taskId ? current.tentative
    : cancelledTaskIds.has(taskId) || (current === null && Array.from(cancelledToolCallIds.values()).includes(null)));
  confirmedToolTask = { id: taskId, hasCallId, tentative };
  return true;
}

function syncTimers() {
  stopTimers();
  if (!connected || (mode !== "dashboard" && mode !== "brief")) return;

  const payload = dashboardState.payload;
  if (mode === "dashboard" && dashboardState.autoRefresh && payload) {
    const hasActive = !payload.daemon_unreachable && !payload.error && payload.tasks?.some(
      (t) => t.status === "running" || t.status === "queued" || t.status === "waiting_for_approval"
    );
    pollTimer = window.setInterval(() => {
      if (!document.hidden && mode === "dashboard" && dashboardState.autoRefresh) {
        void refreshDashboard(true);
      }
    }, hasActive ? 3000 : 5000);
  } else if (mode === "brief" && briefState?.payload?.task) {
    const task = briefState.payload.task;
    if (task.status === "running" || task.status === "queued" || task.status === "waiting_for_approval" || briefState.syncError) {
      pollTimer = window.setInterval(() => {
        if (!document.hidden && mode === "brief") {
          void refreshBrief(true);
        }
      }, task.status === "waiting_for_approval" ? 12000 : 3000);
    }
  }
  const hasClock = Boolean(root.querySelector("[data-phase-started-at]"));
  const countdown = document.getElementById("brief-countdown");
  if (hasClock || countdown) {
    let lastTick = Date.now();
    displayTimer = window.setInterval(() => {
      if (hasClock) updatePhaseClocks(root);
      if (!countdown || mode !== "brief" || !briefState?.payload) return;
      const approval = briefState.payload.approval ?? briefState.payload.task?.approval;
      if (!approval?.is_pending) return;
      const remaining = approvalRemaining(approval);
      if (remaining === undefined) return;
      const now = Date.now();
      const seconds = Math.max(1, Math.floor((now - lastTick) / 1000));
      lastTick = now;
      approval.remaining_sec = approval.expires_at == null ? Math.max(0, remaining - seconds) : remaining;
      countdown.textContent = t("countdown", { time: formatDuration(approval.remaining_sec) });
      if (!approval.remaining_sec && !briefState.submitting) {
        render();
        void refreshBrief(true);
      }
    }, 1000);
  }
}

function render() {
  loadingLabel = null;
  if (mode === "waiting" || mode === "cancelled") {
    const text = mode === "waiting"
      ? toolTaskId ? t("waitingTask", { taskId: toolTaskId }) : t("waiting")
      : toolTaskId ? t("cancelledTaskCall", { taskId: toolTaskId }) : t("cancelledCall");
    const status = el("div", "inline-task-bar");
    status.setAttribute("role", "status");
    status.appendChild(el("span", "inline-task-detail", text)).title = text;
    root.replaceChildren(status);
  } else if (mode === "inline-status" && briefState?.payload?.task) {
    const state = briefState;
    root.replaceChildren(renderInlineTaskStatus(briefState.payload.task, () => {
      state.inlineMode = false;
      switchView("brief");
      render();
    }));
  } else if (mode === "brief" && briefState) {
    const state = briefState;
    const isCurrent = () => mode === "brief" && briefState === state;
    renderBriefView(root, state, {
      rpc,
      host,
      onOpenRetry: (id) => { if (isCurrent()) openTask(id); },
      onBackToDashboard: () => {
        switchView("dashboard");
        syncWebUrl("/");
        if (dashboardState.payload) render();
        void refreshDashboard(false);
      },
      onRefresh: async (afterDecision) => {
        if (isCurrent()) await refreshBrief(false, undefined, afterDecision);
      },
      onRerender: () => {
        if (isCurrent()) render();
      },
      onLocaleChange: (next) => {
        persistLocale(next);
        if (isCurrent()) render();
      },
    });
  } else if (mode === "dashboard") {
    renderDashboardView(root, dashboardState, {
      rpc,
      onOpenTask: openTask,
      onRefresh: (afterDecision) => refreshDashboard(false, afterDecision),
      onRerender: () => { if (mode === "dashboard") render(); },
      onLocaleChange: (next) => {
        persistLocale(next);
        render();
      },
    });
    if (listPosition && dashboardState.payload) {
      const { id, top } = listPosition;
      listPosition = null;
      window.scrollTo?.(0, top);
      const card = Array.from(root.querySelectorAll<HTMLElement>("[data-dashboard-focus]"))
        .find((node) => node.dataset.taskId === id);
      card?.focus({ preventScroll: true });
    }
  }
  syncDocumentTitle();
  syncTimers();
}

function validTask(task: unknown): task is TaskRecord {
  if (!isRecord(task) || typeof task.task_id !== "string" || !task.task_id.trim() || typeof task.status !== "string") return false;
  const textFields = ["title", "label", "final_message", "error", "merge_error"];
  const lists = ["events", "rounds", "steering_messages", "approval_history"];
  return textFields.every((key) => task[key] == null || typeof task[key] === "string") &&
    lists.every((key) => task[key] == null || Array.isArray(task[key])) &&
    (task.cli_spec == null || isRecord(task.cli_spec)) &&
    (task.live_activity == null || (isRecord(task.live_activity) &&
      (task.live_activity.recent == null || Array.isArray(task.live_activity.recent))));
}

function dashboardPayload(data: DashboardPayload): DashboardPayload {
  if (Array.isArray(data.tasks) && data.tasks.every(validTask)) return data;
  if (data.error || data.daemon_conflict || data.daemon_unreachable) return { ...data, tasks: [] };
  return { error: t("invalidResponse") };
}

function sameTaskList(previous: DashboardPayload | null, next: DashboardPayload): boolean {
  const tasks = previous?.tasks;
  if (!tasks || !next.tasks || previous.error || next.error || previous.daemon_conflict || next.daemon_conflict ||
      previous.daemon_unreachable || next.daemon_unreachable || tasks.length !== next.tasks.length) return false;
  return next.tasks.every((task, i) => {
    const old = tasks[i];
    return task.last_event_seq != null && old.task_id === task.task_id && old.last_event_seq === task.last_event_seq &&
      old.label === task.label && old.live_activity?.phase === task.live_activity?.phase &&
      old.live_activity?.current_action === task.live_activity?.current_action &&
      old.pending_cleanup?.prune === task.pending_cleanup?.prune &&
      old.status === task.status && old.updated_at === task.updated_at && old.worktree_exists === task.worktree_exists &&
      old.approval?.is_pending === task.approval?.is_pending && old.approval?.approval_id === task.approval?.approval_id;
  });
}

async function refreshDashboard(silent: boolean, afterDecision = false): Promise<void> {
  if (mode !== "dashboard" || (!afterDecision && refreshRequest)) return;
  const request = refreshRequest = Symbol();
  const localeToken = captureLocaleReadToken();
  let repaint = true;
  if (!silent && !dashboardState.payload) {
    showLoading(message("loadingDashboard"));
  }
  try {
    const data = await rpc.listTasks();
    if (refreshRequest === request) {
      const localeChanged = applyPayloadLocale(data as unknown as Record<string, unknown>, localeToken);
      const next = dashboardPayload(data);
      repaint = !silent || localeChanged || !sameTaskList(dashboardState.payload, next);
      dashboardState.payload = next;
    }
  } catch (err) {
    if (refreshRequest === request) dashboardState.payload = { error: String(err) };
  } finally {
    if (refreshRequest === request) {
      refreshRequest = null;
      if (repaint) render();
    }
  }
}

async function refreshBrief(silent: boolean, approvalId?: string | null, afterDecision = false): Promise<void> {
  if (mode !== "brief" || !briefState || (!afterDecision && (refreshRequest || briefState.submitting))) return;
  const cur = briefState;
  let repaint = true;
  // A decision needs a fresh brief even if a pre-decision refresh is still in flight.
  const request = refreshRequest = Symbol();
  const localeToken = captureLocaleReadToken();
  if (!silent && !cur.payload) {
    showLoading(message("refreshingBrief"));
  }
  try {
    const data = await rpc.getTaskBrief(cur.taskId, approvalId);
    if (refreshRequest !== request || (cur.submitting && !afterDecision)) return;
    const localeChanged = applyPayloadLocale(data as unknown as Record<string, unknown>, localeToken);
    if (!validTask(data.task) || data.task.task_id !== cur.taskId || data.error || data.daemon_conflict || data.daemon_unreachable) {
      const error = data.error || t("invalidResponse");
      if (cur.payload?.task && !data.daemon_conflict) cur.syncError = error;
      else cur.payload = { ...data, task: undefined, error };
      return;
    }
    const previous = cur.payload?.approval ?? cur.payload?.task?.approval;
    const activeApproval = data.approval ?? data.task.approval;
    if (previous && previous.approval_id !== activeApproval?.approval_id) {
      cur.rejectApprovalId = null;
      cur.skipReviewApprovalId = null;
      cur.reworkOpen = false;
      cur.steerDraft = "";
      if (cur.feedback?.tone === "warn") cur.feedback = null;
    }
    // Leave an unchanged form or diff in place. In particular, a poll must not interrupt IME input.
    const unchanged = silent && !localeChanged && !cur.syncError && cur.payload?.task &&
      data.task.last_event_seq != null && cur.payload.task.last_event_seq === data.task.last_event_seq &&
      cur.payload.task.status === data.task.status && cur.payload.task.worktree_exists === data.task.worktree_exists &&
      cur.payload.task.pending_cleanup?.prune === data.task.pending_cleanup?.prune &&
      previous?.approval_id === activeApproval?.approval_id && previous?.is_pending === activeApproval?.is_pending &&
      (previous?.remaining_sec === 0) === (activeApproval?.remaining_sec === 0) && !cur.payload.load_brief;
    cur.syncError = null;
    cur.payload = data;
    if (unchanged && (data.task.status === "waiting_for_approval" || cur.activeTab === "diff")) {
      repaint = false;
      return;
    }
    if (cur.diffState && !silent) {
      // In-flight responses still belong to the old cache, including when the file path is unchanged.
      cur.diffState = { ...cur.diffState, cache: new Map(), loading: new Set(), errors: new Map() };
    }
    if (standaloneWeb) {
      const pendingAid = data.task.status === "waiting_for_approval" && activeApproval?.is_pending ? activeApproval.approval_id : null;
      syncWebUrl(buildWebBriefUrl(data.task.task_id, pendingAid), true);
    }
  } catch (err) {
    if (refreshRequest !== request || (cur.submitting && !afterDecision)) return;
    if (cur.payload?.task) cur.syncError = String(err);
    else cur.payload = { error: String(err) };
  } finally {
    if (refreshRequest === request) {
      refreshRequest = null;
      if (repaint && !cur.submittingPhase) render();
    }
  }
}

function handleStructuredPayload(raw: Record<string, unknown>): boolean {
  applyPayloadLocale(raw);
  const view = raw.view;
  if (view === "inline" || view === "brief") {
    const bp: BriefPayload = raw.task != null && !validTask(raw.task)
      ? { error: t("invalidResponse") } : raw as unknown as BriefPayload;
    const tid = bp.task?.task_id || toolTaskId || "";
    toolTaskId = tid || null;
    const goalExpanded = briefState?.taskId === tid && briefState.goalExpanded;
    const status = bp.task?.status;
    const compact = view === "inline" && bp.timed_out === true && (status === "running" || status === "queued");
    switchView(compact ? "inline-status" : "brief");
    briefState = createBriefViewState(tid, bp, view === "inline");
    briefState.goalExpanded = goalExpanded;
    render();
    if (connected && bp.load_brief && tid) void refreshBrief(true);
    return true;
  }
  if (view === "dashboard" ||
    (mode !== "waiting" && !toolTaskId && (Array.isArray(raw.tasks) || raw.daemon_unreachable || raw.daemon_conflict))) {
    switchView("dashboard");
    dashboardState.payload = dashboardPayload(raw as unknown as DashboardPayload);
    render();
    return true;
  }
  return false;
}

function wireMcpHost(mcpApp: App) {
  // Keep optional host call IDs that the SDK's default notification schemas strip.
  const partialInput = McpUiToolInputPartialNotificationSchema.shape;
  mcpApp.setNotificationHandler(partialInput.method.value, { params: partialInput.params.passthrough() }, (params) => {
    const callId = readToolCallId(params);
    const taskId = readTaskId(params.arguments);
    routeToolNotification(callId, taskId, () => {
      if (activeToolCallId !== null && hasCompleteToolMessage) return;
      if (callId === null && taskId && cancelledTaskIds.has(taskId)) return;
      // Early chunks may only contain a view or an empty object.
      showWaiting(taskId ?? toolTaskId);
    }, { partial: true });
  });

  const toolInput = McpUiToolInputNotificationSchema.shape;
  mcpApp.setNotificationHandler(toolInput.method.value, { params: toolInput.params.passthrough() }, (params) => {
    const callId = readToolCallId(params);
    const args = params.arguments;
    const taskId = readTaskId(args);
    routeToolNotification(callId, taskId, () => {
      const opensDashboard = taskId === null && !isWaitTool && args?.view !== "brief";
      if (taskId !== null || opensDashboard) {
        if (!confirmToolTask(taskId, callId)) return;
      } else if (activeToolCallId !== null && confirmedToolTask) {
        return;
      }
      hasCompleteToolMessage = true;
      toolTaskId = taskId;
      const pendingResult = taskId === null ? undefined : pendingCancelledTaskResults.get(taskId);
      pendingCancelledTaskResults.clear();
      if (pendingResult) {
        pendingResult();
        return;
      }
      if (activeToolCallId !== null && toolResultForCall &&
          (toolResultForCall.taskId === null || toolResultForCall.taskId === taskId)) {
        toolResultForCall.taskId = taskId;
        if (mode === "brief" && taskId && briefState?.payload && !briefState.payload.task && briefState.taskId !== taskId) {
          briefState = createBriefViewState(taskId, briefState.payload, briefState.inlineMode);
          render();
        }
        return;
      }
      toolResultForCall = null;
      if (briefState?.taskId !== toolTaskId) briefState = null;
      if (toolTaskId || isWaitTool || args?.view === "brief") {
        showWaiting(toolTaskId);
      } else {
        if (mode !== "dashboard") switchView("dashboard");
        if (dashboardState.payload) {
          render();
        } else {
          showLoading(message("loadingAppDashboard"));
        }
        scheduleDashboardFallback();
      }
    });
  });

  const toolResult = McpUiToolResultNotificationSchema.shape;
  mcpApp.setNotificationHandler(toolResult.method.value, { params: toolResult.params.passthrough() }, (result) => {
    const callId = readToolCallId(result);
    let payload = isRecord(result.structuredContent) ? result.structuredContent : undefined;
    const textBlock = Array.isArray(result.content)
      ? result.content.find(
          (item): item is { type: "text"; text: string } => item.type === "text"
        )
      : undefined;
    if (!payload && textBlock?.text) {
      try {
        const parsed = JSON.parse(textBlock.text);
        if (isRecord(parsed)) payload = parsed;
      } catch {
        // plain text summary
      }
    }
    const resultTask = payload?.task;
    const resultTaskId = resultTask && typeof resultTask === "object"
      ? readTaskId(resultTask as Record<string, unknown>) : readTaskId(payload);
    routeToolNotification(callId, resultTaskId, function handleResult() {
      if (payload?.view === "dashboard") {
        if (!confirmToolTask(null, callId)) return;
        toolTaskId = null;
        briefState = null;
      } else if (resultTaskId) {
        if (callId === null && resultTaskId !== confirmedToolTask?.id && cancelledTaskIds.has(resultTaskId)) {
          if (activeToolCallId !== null && !hasCompleteToolMessage) pendingCancelledTaskResults.set(resultTaskId, handleResult);
          return;
        }
        if (!confirmToolTask(resultTaskId, callId)) return;
      } else if (callId === null && activeToolCallId !== null && (toolResultForCall || briefState?.payload?.task)) {
        // Keep the result already shown when a later notification has no identifying information.
        return;
      }
      pendingCancelledTaskResults.clear();
      hasCompleteToolMessage = true;
      const resolvedTaskId = resultTaskId ?? (callId === null ? confirmedToolTask?.id ?? toolTaskId : null);
      if (payload && handleStructuredPayload(payload)) {
        toolResultForCall = { taskId: resolvedTaskId };
      } else if (toolTaskId || mode === "waiting") {
        handleStructuredPayload({
          view: "brief",
          daemon_conflict: payload?.daemon_conflict,
          daemon_unreachable: payload?.daemon_unreachable,
          daemon_url: payload?.daemon_url,
          error: payload?.error || textBlock?.text || t("noTaskStatus"),
        });
        toolResultForCall = { taskId: resolvedTaskId };
      } else if (connected && canLoadDashboardFallback()) {
        clearDashboardFallback();
        void refreshDashboard(false);
      }
    });
  });

  const toolCancelled = McpUiToolCancelledNotificationSchema.shape;
  mcpApp.setNotificationHandler(toolCancelled.method.value, { params: toolCancelled.params.passthrough() }, (params) => {
    routeToolNotification(readToolCallId(params), null, () => {
      cancelledToolCallIds.set(activeToolCallId, confirmedToolTask?.id ?? null);
      if (toolTaskId) cancelledTaskIds.add(toolTaskId);
      pendingCancelledTaskResults.clear();
      switchView("cancelled");
      render();
    });
  });

  mcpApp.onteardown = async () => {
    connected = false;
    refreshRequest = null;
    stopTimers();
    clearDashboardFallback();
    return {};
  };
  mcpApp.onhostcontextchanged = applyHostContext;
}

function openWebRouteFromLocation() {
  const { taskId, approvalId } = readWebRoute();
  if (taskId) {
    switchView("brief");
    briefState = createBriefViewState(taskId, null, false);
    showLoading(message("loadingBrief", { taskId }));
    void refreshBrief(true, approvalId);
  } else {
    switchView("dashboard");
    if (dashboardState.payload) render();
    void refreshDashboard(false);
  }
}

if (app) {
  wireMcpHost(app);
} else {
  window.addEventListener?.("popstate", () => {
    if (!connected) return;
    openWebRouteFromLocation();
  });
}

document.addEventListener?.("visibilitychange", () => {
  if (document.hidden || !connected) return;

  if (mode === "dashboard" && dashboardState.autoRefresh && dashboardState.payload) {
    void refreshDashboard(true);
  } else if (mode === "brief") {
    const status = briefState?.payload?.task?.status;
    if (status === "running" || status === "queued" || status === "waiting_for_approval" || briefState?.syncError) void refreshBrief(true);
  }
});

async function boot() {
  initLocale();
  const bootstrap = !app ? readWebBootstrap() : null;
  if (bootstrap) applyPayloadLocale(bootstrap);
  showLoading(message("connecting"));
  if (!app) {
    connected = true;
    if (bootstrap && handleStructuredPayload(bootstrap)) {
      return;
    }
    openWebRouteFromLocation();
    return;
  }
  try {
    await app.connect();
    connected = true;
    applyHostContext(app.getHostContext());
    if (briefState?.payload?.load_brief) void refreshBrief(true);
    syncTimers();
    scheduleDashboardFallback();
  } catch (err) {
    if (mode !== "cancelled") {
      loadingLabel = null;
      root.replaceChildren(el("div", "alert danger", t("hostConnectionFailed", { error: String(err) })));
    }
  }
}

void boot();
