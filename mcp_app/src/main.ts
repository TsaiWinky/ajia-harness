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
import { TaskWatches } from "./task_watch";
import { HostBridge } from "./host";
import { el, formatDuration } from "./markdown";
import { HttpDaemonRpc, McpAppRpc, type HarnessRpc } from "./rpc";
import type { BriefPayload, DashboardPayload } from "./types";
import {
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
const app = standaloneWeb ? null : new App({ name: "Ajia Harness", version: "0.3.4" }, {});
const appRpc = app ? new McpAppRpc(app) : null;
const rpc: HarnessRpc = appRpc ?? new HttpDaemonRpc();
const host = new HostBridge(app);
const watches = appRpc && new TaskWatches(appRpc, host, (taskId, error) => {
  if (mode !== "brief" || briefState?.taskId !== taskId) return;
  if (error) briefState.feedback = { tone: "warn", text: error };
  render();
});
let lastWatchReceipt: string | undefined;

function armPaneWatch(payload?: BriefPayload | null) {
  const id = payload?.watch_id;
  const taskId = payload?.task?.task_id;
  if (!connected || !id || !taskId || id === lastWatchReceipt || !host.canMessage()) return;
  lastWatchReceipt = id;
  watches?.start(taskId, id);
}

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
  if (!standaloneWeb) return;
  if (mode === "brief" && briefState) {
    const label = briefState.payload?.task?.label || briefState.taskId;
    document.title = label ? `${label} · Ajia Harness` : "Ajia Harness 决策简报";
    return;
  }
  const pending = dashboardState.payload?.counts?.waiting_for_approval ?? 0;
  document.title = pending > 0 ? `(${pending} 待定夺) Ajia Harness 控制塔` : "Ajia Harness 控制塔";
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

function applyHostContext(ctx: McpUiHostContext | undefined) {
  if (!ctx) return;
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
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
    if (task.status === "running" || task.status === "queued") {
      pollTimer = window.setInterval(() => {
        if (!document.hidden && mode === "brief") {
          void refreshBrief(true);
        }
      }, 3000);
    }
  }
  const hasClock = Boolean(root.querySelector("[data-phase-started-at]"));
  const countdown = document.getElementById("brief-countdown");
  if (hasClock || countdown) {
    displayTimer = window.setInterval(() => {
      if (hasClock) updatePhaseClocks(root);
      if (!countdown || mode !== "brief" || !briefState?.payload) return;
      const approval = briefState.payload.approval ?? briefState.payload.task?.approval;
      if (!approval?.is_pending || typeof approval.remaining_sec !== "number") return;
      approval.remaining_sec = Math.max(0, approval.remaining_sec - 1);
      countdown.textContent = `剩余 ${formatDuration(approval.remaining_sec)}`;
    }, 1000);
  }
}

function render() {
  if (mode === "waiting" || mode === "cancelled") {
    const text = mode === "waiting"
      ? toolTaskId ? `正在等待任务 ${toolTaskId} 状态更新…` : "正在等待任务状态更新…"
      : toolTaskId ? `任务 ${toolTaskId} 的工具调用已取消。` : "工具调用已取消。";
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
      watching: watches?.has(state.taskId) ?? false,
      onToggleWatch: () => {
        if (watches?.has(state.taskId)) watches.stop(state.taskId);
        else watches?.start(state.taskId);
      },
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
    });
  } else if (mode === "dashboard") {
    renderDashboardView(root, dashboardState, {
      rpc,
      onOpenTask: (taskId, approvalId) => {
        switchView("brief");
        briefState = createBriefViewState(taskId, null, false);
        syncWebUrl(buildWebBriefUrl(taskId, approvalId));
        root.replaceChildren(el("div", "loading-shell", `正在加载任务 ${taskId} 决策简报...`));
        void refreshBrief(true, approvalId);
      },
      onRefresh: () => refreshDashboard(false),
      onRerender: render,
    });
  }
  syncDocumentTitle();
  syncTimers();
}

async function refreshDashboard(silent: boolean): Promise<void> {
  if (mode !== "dashboard" || refreshRequest) return;
  const request = refreshRequest = Symbol();
  if (!silent && !dashboardState.payload) {
    root.replaceChildren(el("div", "loading-shell", "正在加载控制塔..."));
  }
  try {
    const data = await rpc.listTasks();
    if (refreshRequest === request) dashboardState.payload = data;
  } catch (err) {
    if (refreshRequest === request) dashboardState.payload = { error: String(err) };
  } finally {
    if (refreshRequest === request) {
      refreshRequest = null;
      render();
    }
  }
}

async function refreshBrief(silent: boolean, approvalId?: string | null, afterDecision = false): Promise<void> {
  if (mode !== "brief" || !briefState || (!afterDecision && (refreshRequest || briefState.submittingPhase))) return;
  const cur = briefState;
  // A decision needs a fresh brief even if a pre-decision refresh is still in flight.
  const request = refreshRequest = Symbol();
  if (!silent && !cur.payload) {
    root.replaceChildren(el("div", "loading-shell", "正在刷新任务简报..."));
  }
  try {
    const data = await rpc.getTaskBrief(cur.taskId, approvalId);
    if (refreshRequest !== request || cur.submittingPhase) return;
    const files = data.approval?.changed_files || data.task?.approval?.changed_files || [];
    if (cur.diffState && files.length) {
      if (!cur.payload) cur.diffState.selectedFile = files[0];
      cur.diffState.changedFiles = [...files];
      cur.diffState.cache.clear();
    }
    cur.payload = data;
    if (standaloneWeb && data.task?.task_id) {
      const activeApproval = data.approval ?? data.task.approval;
      const pendingAid = activeApproval?.is_pending ? activeApproval.approval_id : null;
      syncWebUrl(buildWebBriefUrl(data.task.task_id, pendingAid), true);
    }
  } catch (err) {
    if (refreshRequest !== request || cur.submittingPhase) return;
    if (cur.payload) cur.feedback = { tone: "danger", text: String(err) };
    else cur.payload = { error: String(err) };
  } finally {
    if (refreshRequest === request) {
      refreshRequest = null;
      if (!cur.submittingPhase) render();
    }
  }
}

function handleStructuredPayload(raw: Record<string, unknown>): boolean {
  const view = raw.view;
  if (view === "inline" || view === "brief") {
    const bp = raw as unknown as BriefPayload;
    const tid = bp.task?.task_id || toolTaskId || "";
    toolTaskId = tid || null;
    const goalExpanded = briefState?.taskId === tid && briefState.goalExpanded;
    const status = bp.task?.status;
    const compact = view === "inline" && bp.timed_out === true && (status === "running" || status === "queued");
    switchView(compact ? "inline-status" : "brief");
    briefState = createBriefViewState(tid, bp, view === "inline");
    briefState.goalExpanded = goalExpanded;
    render();
    armPaneWatch(bp);
    if (connected && bp.load_brief && tid) void refreshBrief(true);
    return true;
  }
  if (view === "dashboard" ||
    (mode !== "waiting" && !toolTaskId && (Array.isArray(raw.tasks) || raw.daemon_unreachable))) {
    switchView("dashboard");
    dashboardState.payload = raw as unknown as DashboardPayload;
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
          root.replaceChildren(el("div", "loading-shell", "正在加载 Ajia Harness 控制塔..."));
        }
        scheduleDashboardFallback();
      }
    });
  });

  const toolResult = McpUiToolResultNotificationSchema.shape;
  mcpApp.setNotificationHandler(toolResult.method.value, { params: toolResult.params.passthrough() }, (result) => {
    const callId = readToolCallId(result);
    let payload = result.structuredContent;
    const textBlock = Array.isArray(result.content)
      ? result.content.find(
          (item): item is { type: "text"; text: string } => item.type === "text"
        )
      : undefined;
    if (!payload && textBlock?.text) {
      try {
        const parsed = JSON.parse(textBlock.text);
        if (parsed && typeof parsed === "object") payload = parsed;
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
          daemon_unreachable: payload?.daemon_unreachable,
          daemon_url: payload?.daemon_url,
          error: payload?.error || textBlock?.text || "未收到任务状态。",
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
    stopTimers();
    clearDashboardFallback();
    try { await watches?.handBack(); } catch { /* The host may already be disconnected. */ }
    return {};
  };
  mcpApp.onhostcontextchanged = applyHostContext;
}

function openWebRouteFromLocation() {
  const { taskId, approvalId } = readWebRoute();
  if (taskId) {
    switchView("brief");
    briefState = createBriefViewState(taskId, null, false);
    root.replaceChildren(el("div", "loading-shell", `正在加载任务 ${taskId} 决策简报...`));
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
    if (status === "running" || status === "queued") void refreshBrief(true);
  }
});

async function boot() {
  if (!app) {
    connected = true;
    const bootstrap = readWebBootstrap();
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
    armPaneWatch(briefState?.payload);
    if (briefState?.payload?.load_brief) void refreshBrief(true);
    syncTimers();
    scheduleDashboardFallback();
  } catch (err) {
    if (mode !== "cancelled") {
      root.replaceChildren(el("div", "alert danger", `连接宿主失败：${String(err)}`));
    }
  }
}

void boot();
