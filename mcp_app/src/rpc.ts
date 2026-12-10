import type { App } from "@modelcontextprotocol/ext-apps";
import { t } from "./i18n";
import type {
  ApprovalDecision,
  BriefPayload,
  DashboardPayload,
  DiffPayload,
  ResolveApprovalPayload,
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

export interface HarnessRpc {
  listTasks(status?: string | null): Promise<DashboardPayload>;
  getTaskBrief(taskId: string, approvalId?: string | null): Promise<BriefPayload>;
  getTaskDiff(
    taskId: string,
    filePath?: string | null,
    offset?: number,
    maxChars?: number,
    round?: number,
  ): Promise<DiffPayload>;
  resolveApproval(params: ResolveApprovalParams): Promise<ResolveApprovalPayload>;
  rollbackRound(params: RollbackRoundParams): Promise<ResolveApprovalPayload>;
  pruneTasks(): Promise<{ ok?: boolean; pruned_count?: number; error?: string }>;
  cancelTask(taskId: string, reason?: string | null): Promise<ResolveApprovalPayload>;
  retryTask(taskId: string): Promise<ResolveApprovalPayload>;
  resumeTask(taskId: string, instruction?: string | null): Promise<ResolveApprovalPayload>;
}

export class McpAppRpc implements HarnessRpc {
  private inFlight = 0;
  private queue: Array<() => void> = [];

  constructor(private readonly app: App) {}

  private acquire(): Promise<void> {
    if (this.inFlight < MAX_IN_FLIGHT) {
      this.inFlight += 1;
      return Promise.resolve();
    }
    return new Promise((resolve) => {
      this.queue.push(() => {
        this.inFlight += 1;
        resolve();
      });
    });
  }

  private release(): void {
    this.inFlight = Math.max(0, this.inFlight - 1);
    const next = this.queue.shift();
    if (next) next();
  }

  private async call<T extends Record<string, unknown>>(
    name: string,
    args: Record<string, unknown> = {}
  ): Promise<T> {
    await this.acquire();
    try {
      const res = await this.app.callServerTool({ name, arguments: args });
      let data: Record<string, unknown> | null = null;
      if (res.structuredContent && typeof res.structuredContent === "object") {
        data = res.structuredContent as Record<string, unknown>;
      } else if (Array.isArray(res.content)) {
        const textBlock = res.content.find(
          (item): item is { type: "text"; text: string } =>
            Boolean(item && typeof item === "object" && "text" in item)
        );
        if (textBlock?.text) {
          try {
            data = JSON.parse(textBlock.text) as Record<string, unknown>;
          } catch {
            data = { error: textBlock.text };
          }
        }
      }
      if (!data) data = {};
      if (res.isError && !data.error) {
        data.error = `Tool ${name} returned an error`;
      }
      return data as T;
    } finally {
      this.release();
    }
  }

  listTasks(status?: string | null): Promise<DashboardPayload> {
    const args: Record<string, unknown> = {};
    if (status && status !== "all") args.status = status;
    return this.call<DashboardPayload>("app_list_tasks", args);
  }

  getTaskBrief(taskId: string, approvalId?: string | null): Promise<BriefPayload> {
    const args: Record<string, unknown> = { task_id: taskId };
    if (approvalId) args.approval_id = approvalId;
    return this.call<BriefPayload>("app_get_task_brief", args);
  }

  getTaskDiff(
    taskId: string,
    filePath?: string | null,
    offset = 0,
    maxChars = 60000,
    round?: number,
  ): Promise<DiffPayload> {
    const args: Record<string, unknown> = {
      task_id: taskId,
      offset,
      max_chars: maxChars,
    };
    if (filePath) args.file_path = filePath;
    if (round !== undefined) args.round = round;
    return this.call<DiffPayload>("app_get_task_diff", args);
  }

  resolveApproval(params: ResolveApprovalParams): Promise<ResolveApprovalPayload> {
    return this.call<ResolveApprovalPayload>("app_resolve_approval", {
      protocol_version: 2,
      task_id: params.task_id,
      approval_id: params.approval_id,
      decision: params.decision,
      steer_note: params.steer_note ?? null,
      ...(params.commit_subject === undefined ? {} : { commit_subject: params.commit_subject }),
      ...(params.confirm_skip_review === undefined ? {} : { confirm_skip_review: params.confirm_skip_review }),
    });
  }

  rollbackRound(params: RollbackRoundParams): Promise<ResolveApprovalPayload> {
    return this.call<ResolveApprovalPayload>("app_rollback_round", { ...params, protocol_version: 2 });
  }

  pruneTasks(): Promise<{ ok?: boolean; pruned_count?: number; error?: string }> {
    return this.call("app_prune_tasks", {});
  }

  cancelTask(taskId: string, reason?: string | null): Promise<ResolveApprovalPayload> {
    return this.call<ResolveApprovalPayload>("app_cancel_task", {
      task_id: taskId,
      ...(reason === undefined ? {} : { reason }),
    });
  }

  retryTask(taskId: string): Promise<ResolveApprovalPayload> {
    return this.call<ResolveApprovalPayload>("app_retry_task", { task_id: taskId });
  }

  resumeTask(taskId: string, instruction?: string | null): Promise<ResolveApprovalPayload> {
    return this.call<ResolveApprovalPayload>("app_resume_task", {
      task_id: taskId,
      instruction: instruction ?? null,
    });
  }
}

export class HttpDaemonRpc implements HarnessRpc {
  constructor(private readonly baseUrl = "") {}

  private url(path: string): string {
    return this.baseUrl ? `${this.baseUrl.replace(/\/+$/, "")}${path}` : path;
  }

  private async requestJson(
    path: string,
    init: RequestInit = {}
  ): Promise<{ ok: boolean; status: number; data: Record<string, unknown> }> {
    const headers: Record<string, string> = {
      Accept: "application/json",
      ...((init.headers as Record<string, string> | undefined) ?? {}),
    };
    if (init.body !== undefined && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    try {
      const res = await fetch(this.url(path), {
        credentials: "same-origin",
        ...init,
        headers,
      });
      let data: Record<string, unknown> = {};
      try {
        const parsed = await res.json();
        if (parsed && typeof parsed === "object") {
          data = parsed as Record<string, unknown>;
        }
      } catch {
        // Non-JSON error body
      }
      if (!res.ok && !data.error) {
        data.error = `HTTP ${res.status}`;
      }
      return { ok: res.ok, status: res.status, data };
    } catch (err) {
      return {
        ok: false,
        status: 0,
        data: {
          daemon_unreachable: true,
          daemon_url: this.baseUrl || window.location?.origin || "http://127.0.0.1:18923",
          error: t("daemonConnectionFailed", { error: String(err) }),
        },
      };
    }
  }

  async listTasks(status?: string | null): Promise<DashboardPayload> {
    const query = status && status !== "all" ? `?status=${encodeURIComponent(status)}` : "";
    const { ok, status: code, data } = await this.requestJson(`/api/tasks${query}`);
    if (!ok) {
      return {
        view: "dashboard",
        mode: "b_daemon",
        daemon_conflict: Boolean(data.daemon_conflict),
        daemon_unreachable: !data.daemon_conflict && (code === 0 || code === 503 || Boolean(data.daemon_unreachable)),
        daemon_url: typeof data.daemon_url === "string" ? data.daemon_url : undefined,
        error: typeof data.error === "string" ? data.error : `HTTP ${code}`,
      };
    }
    return {
      view: "dashboard",
      mode: "b_daemon",
      ...(data as unknown as DashboardPayload),
    };
  }

  async getTaskBrief(taskId: string, approvalId?: string | null): Promise<BriefPayload> {
    const params = new URLSearchParams({ task_id: taskId });
    if (approvalId) params.set("approval_id", approvalId);
    const { ok, status: code, data } = await this.requestJson(`/api/brief?${params.toString()}`);
    if (!ok) {
      return {
        view: "brief",
        mode: "b_daemon",
        daemon_conflict: Boolean(data.daemon_conflict),
        daemon_unreachable: !data.daemon_conflict && (code === 0 || code === 503 || Boolean(data.daemon_unreachable)),
        daemon_url: typeof data.daemon_url === "string" ? data.daemon_url : undefined,
        error: typeof data.error === "string" ? data.error : `HTTP ${code}`,
      };
    }
    return {
      view: "brief",
      mode: "b_daemon",
      ...(data as unknown as BriefPayload),
    };
  }

  async getTaskDiff(
    taskId: string,
    filePath?: string | null,
    offset = 0,
    maxChars = 60000,
    round?: number,
  ): Promise<DiffPayload> {
    const params = new URLSearchParams({
      mode: "diff",
      parsed: "1",
      offset: String(offset),
      max_chars: String(maxChars),
    });
    if (filePath) params.set("file_path", filePath);
    if (round !== undefined) params.set("round", String(round));
    const { data } = await this.requestJson(
      `/tasks/${encodeURIComponent(taskId)}/inspect?${params.toString()}`
    );
    return {
      mode: "b_daemon",
      ...(data as unknown as DiffPayload),
    };
  }

  async resolveApproval(params: ResolveApprovalParams): Promise<ResolveApprovalPayload> {
    const { ok, data } = await this.requestJson("/api/approve", {
      method: "POST",
      body: JSON.stringify({
        task_id: params.task_id,
        approval_id: params.approval_id,
        decision: params.decision,
        steer_note: params.steer_note ?? null,
        source: "localhost_web_ui",
        ...(params.commit_subject === undefined ? {} : { commit_subject: params.commit_subject }),
        ...(params.confirm_skip_review === undefined ? {} : { confirm_skip_review: params.confirm_skip_review }),
      }),
    });
    return {
      mode: "b_daemon",
      ...(data as unknown as ResolveApprovalPayload),
      ok: ok && data.ok !== false,
    };
  }

  async rollbackRound(params: RollbackRoundParams): Promise<ResolveApprovalPayload> {
    const { ok, data } = await this.requestJson(
      `/api/tasks/${encodeURIComponent(params.task_id)}/rollback`,
      {
        method: "POST",
        body: JSON.stringify({
          target_round: params.target_round,
          mode: params.mode,
          steer_note: params.steer_note ?? null,
          request_id: params.request_id,
          expected_event_seq: params.expected_event_seq,
          source: "localhost_web_ui",
        }),
      }
    );
    return {
      mode: "b_daemon",
      ...(data as unknown as ResolveApprovalPayload),
      ok: ok && data.ok !== false,
    };
  }

  async pruneTasks(): Promise<{ ok?: boolean; pruned_count?: number; error?: string }> {
    const { ok, data } = await this.requestJson("/tasks/prune", {
      method: "POST",
      body: "{}",
    });
    const prunedCount = Array.isArray(data.pruned)
      ? data.pruned.length
      : typeof data.pruned_count === "number"
        ? data.pruned_count
        : 0;
    return {
      ok,
      pruned_count: prunedCount,
      ...(ok ? {} : { error: typeof data.error === "string" ? data.error : t("pruneFailed") }),
    };
  }

  async retryTask(taskId: string): Promise<ResolveApprovalPayload> {
    const { ok, data } = await this.requestJson(
      `/tasks/${encodeURIComponent(taskId)}/retry`,
      { method: "POST", body: "{}" }
    );
    return {
      mode: "b_daemon",
      ...(data as unknown as ResolveApprovalPayload),
      ok,
    };
  }

  async cancelTask(taskId: string, reason?: string | null): Promise<ResolveApprovalPayload> {
    const { ok, data } = await this.requestJson(`/tasks/${encodeURIComponent(taskId)}/cancel`, {
      method: "POST",
      body: JSON.stringify({ reason }),
    });
    return { mode: "b_daemon", ...(data as unknown as ResolveApprovalPayload), ok: ok && data.ok !== false };
  }

  async resumeTask(taskId: string, instruction?: string | null): Promise<ResolveApprovalPayload> {
    const { ok, data } = await this.requestJson(
      `/tasks/${encodeURIComponent(taskId)}/resume`,
      {
        method: "POST",
        body: JSON.stringify({
          instruction: instruction ?? null,
          source: "localhost_web_ui",
        }),
      }
    );
    return {
      mode: "b_daemon",
      ...(data as unknown as ResolveApprovalPayload),
      ok,
    };
  }
}
