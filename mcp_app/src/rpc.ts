import type { McpClient } from "./mcp";
import { isRecord, type JsonObject } from "./types";
import { t, type Locale } from "./i18n";
import type {
  ApprovalDecision,
  BriefPayload,
  DashboardPayload,
  DiffPayload,
  PrunePayload,
  ResolveApprovalPayload,
  UiPreferencesPayload,
} from "./types";

const MAX_IN_FLIGHT = 3;

export interface ResolveApprovalParams {
  task_id: string;
  approval_id: string;
  decision: ApprovalDecision;
  steer_note?: string | null;
  commit_subject?: string;
  confirm_skip_review?: boolean;
}

export interface RollbackRoundParams {
  task_id: string;
  target_round: number;
  mode: "rework" | "prepare_approval";
  steer_note?: string | null;
  request_id?: string;
  expected_event_seq?: number;
}

// Both tool responses and host notifications can carry a text-only JSON fallback.
export function readToolResult(result: JsonObject) {
  const block = Array.isArray(result.content)
    ? result.content.find(item => isRecord(item) && item.type === "text" && typeof item.text === "string")
    : undefined;
  const text: string | undefined = block?.text;
  let payload = result.structuredContent;
  if (!isRecord(payload) && text) {
    try { payload = JSON.parse(text); } catch { /* Plain text summary. */ }
  }
  return { payload: isRecord(payload) ? payload : undefined, text };
}

// Keep the wire formats next to each other. Never fall back to HTTP if a host call fails.
export class HarnessRpc {
  private inFlight = 0;
  private queue: Array<() => void> = [];

  constructor(private readonly app: McpClient | null, private readonly baseUrl = "") {}

  private async call<T extends object>(name: string, args: JsonObject = {}): Promise<T> {
    if (!this.app) throw new Error("Missing MCP host");
    if (this.inFlight < MAX_IN_FLIGHT) this.inFlight++;
    else await new Promise<void>(resolve => this.queue.push(resolve));
    try {
      const result = await this.app.request("tools/call", { name, arguments: args });
      const { payload, text } = readToolResult(result);
      const data = payload ?? { error: text || t("invalidResponse") };
      if (result.isError) {
        data.ok = false;
        if (!data.error) data.error = text || `Tool ${name} returned an error`;
      }
      return data as T;
    } finally {
      // Hand off the occupied slot directly, even on timeout or transport error.
      const next = this.queue.shift();
      if (next) next();
      else this.inFlight--;
    }
  }

  private async http(path: string, body?: JsonObject) {
    // Only reads have a client deadline. Verification and merge use server timeouts.
    const controller = body && path !== "/roles/preflight" ? null : new AbortController();
    const timeout = controller ? window.setTimeout(() => controller.abort(), 30_000) : null;
    try {
      const res = await fetch(this.baseUrl.replace(/\/+$/, "") + path, {
        signal: controller?.signal,
        credentials: "same-origin",
        method: body ? "POST" : "GET",
        headers: body ? { Accept: "application/json", "Content-Type": "application/json" } : { Accept: "application/json" },
        body: JSON.stringify(body),
      });
      const parsed: unknown = await res.json().catch(() => null);
      const data = isRecord(parsed) ? parsed : {};
      const ok = res.ok && data.ok !== false && !data.error && Object.keys(data).length > 0;
      if (!ok && typeof data.error !== "string") data.error = res.ok ? t("invalidResponse") : `HTTP ${res.status}`;
      return { ok, status: res.status, data };
    } catch (err) {
      const data: JsonObject = {
        daemon_unreachable: true,
        daemon_url: this.baseUrl || window.location?.origin || "http://127.0.0.1:18923",
        error: t("daemonConnectionFailed", { error: String(err) }),
      };
      return { ok: false, status: 0, data };
    } finally {
      if (timeout !== null) window.clearTimeout(timeout);
    }
  }

  private async view<V extends "brief" | "dashboard">(view: V, path: string) {
    const { ok, status, data } = await this.http(path);
    const base = { view, mode: "b_daemon" };
    if (ok) return { ...base, ...data };
    return {
      ...base,
      daemon_conflict: Boolean(data.daemon_conflict),
      daemon_unreachable: !data.daemon_conflict && (status === 0 || status === 503 || Boolean(data.daemon_unreachable)),
      daemon_url: typeof data.daemon_url === "string" ? data.daemon_url : undefined,
      error: typeof data.error === "string" ? data.error : `HTTP ${status}`,
    };
  }

  async roles(options?: JsonObject): Promise<JsonObject> {
    if (this.app) return this.call("list_cli_roles", options);
    return (await this.http(options ? "/roles/preflight" : "/roles", options)).data;
  }

  listTasks(status?: string | null): Promise<DashboardPayload> {
    const filter = status && status !== "all" ? status : null;
    if (this.app) return this.call("app_list_tasks", filter ? { status: filter } : {});
    return this.view("dashboard", filter ? `/api/tasks?status=${encodeURIComponent(filter)}` : "/api/tasks");
  }

  getTaskBrief(taskId: string, approvalId?: string | null): Promise<BriefPayload> {
    const args = { task_id: taskId, ...(approvalId ? { approval_id: approvalId } : {}) };
    if (this.app) return this.call("app_get_task_brief", args);
    return this.view("brief", `/api/brief?${new URLSearchParams(args)}`);
  }

  async getTaskDiff(
    taskId: string, filePath?: string | null, offset = 0, maxChars = 60000, round?: number,
  ): Promise<DiffPayload> {
    const args = {
      offset, max_chars: maxChars,
      ...(filePath ? { file_path: filePath } : {}),
      ...(round !== undefined ? { round } : {}),
    };
    if (this.app) return this.call("app_get_task_diff", { task_id: taskId, ...args });
    const query = new URLSearchParams({ mode: "diff", parsed: "1" });
    for (const [key, value] of Object.entries(args)) query.set(key, String(value));
    const { data } = await this.http(`/tasks/${encodeURIComponent(taskId)}/inspect?${query}`);
    return { mode: "b_daemon", task_id: taskId, ...data };
  }

  private async decision(path: string, args: JsonObject): Promise<ResolveApprovalPayload> {
    const { ok, data, status } = await this.http(path, { ...args, source: "localhost_web_ui" });
    return { mode: "b_daemon", ...data, signInRequired: status === 403, ok: ok && data.ok === true };
  }

  resolveApproval(params: ResolveApprovalParams): Promise<ResolveApprovalPayload> {
    const args = { ...params, steer_note: params.steer_note ?? null };
    if (this.app) return this.call("app_resolve_approval", { ...args, protocol_version: 2 });
    return this.decision("/api/approve", args);
  }

  rollbackRound(params: RollbackRoundParams): Promise<ResolveApprovalPayload> {
    if (this.app) return this.call("app_rollback_round", { ...params, protocol_version: 2 });
    const { task_id, ...args } = params;
    return this.decision(`/api/tasks/${encodeURIComponent(task_id)}/rollback`, {
      ...args, steer_note: args.steer_note ?? null,
    });
  }

  async pruneTasks(): Promise<PrunePayload> {
    if (this.app) return this.call("app_prune_tasks");
    const { ok, data, status } = await this.http("/tasks/prune", {});
    const count = Array.isArray(data.pruned) ? data.pruned.length : data.pruned_count;
    return {
      ok: ok && typeof count === "number",
      signInRequired: status === 403,
      pruned_count: typeof count === "number" ? count : 0,
      ...(ok ? {} : { error: typeof data.error === "string" ? data.error : t("pruneFailed") }),
    };
  }

  private async taskAction(
    taskId: string, action: "retry" | "resume" | "cancel", args: JsonObject = {},
  ): Promise<ResolveApprovalPayload> {
    if (this.app) return this.call(`app_${action}_task`, { task_id: taskId, ...args });
    if (action === "resume") args.source = "localhost_web_ui";
    const { ok, data } = await this.http(`/tasks/${encodeURIComponent(taskId)}/${action}`, args);
    return { mode: "b_daemon", ...data, ok };
  }

  cancelTask(taskId: string, reason?: string | null) {
    return this.taskAction(taskId, "cancel", reason === undefined ? {} : { reason });
  }

  retryTask(taskId: string) {
    return this.taskAction(taskId, "retry");
  }

  resumeTask(taskId: string, instruction?: string | null) {
    return this.taskAction(taskId, "resume", { instruction: instruction ?? null });
  }

  async setUiPreferences(prefs: { locale: Locale }): Promise<UiPreferencesPayload> {
    const args = { locale: prefs.locale };
    if (this.app) return this.call("app_set_ui_preferences", args);
    const { ok, data } = await this.http("/api/ui-preferences", args);
    return { ...data, ok: ok && data.ok === true };
  }
}
