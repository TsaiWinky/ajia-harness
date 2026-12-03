import type { HostBridge } from "./host";
import type { McpAppRpc } from "./rpc";

const notices: Record<string, string> = {
  waiting_for_approval: "待人工定夺，请查看任务简报。",
  completed: "已完成，可读取任务摘要。",
  failed: "执行失败，请查看任务错误。",
  cancelled: "已取消。",
};

type Watch = { clientId: string; receipt?: string; timer?: number; failures: number };

// Owned by the mounted pane, independently of its current dashboard or brief view.
export class TaskWatches {
  private readonly tasks = new Map<string, Watch>();

  constructor(
    private readonly rpc: McpAppRpc,
    private readonly host: HostBridge,
    private readonly onChange: (taskId: string, error?: string) => void,
  ) {}

  has(taskId: string) { return this.tasks.has(taskId); }

  stop(taskId: string) {
    const watch = this.tasks.get(taskId);
    if (!watch) return;
    window.clearTimeout(watch.timer);
    this.tasks.delete(taskId);
    if (watch.receipt) void this.rpc.watchStatus(taskId, watch.clientId, watch.receipt, true).catch(() => {});
    this.onChange(taskId);
  }

  start(taskId: string, receipt?: string) {
    if (!this.host.canMessage()) return;
    const current = this.tasks.get(taskId);
    if (current && (!receipt || current.receipt === receipt)) return;
    this.stop(taskId);
    const clientId = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`;
    const watch: Watch = { clientId, receipt, failures: 0 };
    this.tasks.set(taskId, watch);
    this.onChange(taskId);
    void this.check(taskId, watch);
  }

  async handBack() {
    const ids = [...this.tasks.keys()];
    for (const id of ids) this.stop(id);
    if (ids.length) {
      await this.host.sendConversationMessage(
        `[Ajia Harness] 控制塔已关闭，请用 wait_cli_task 继续跟进：${ids.join("、")}。`
      );
    }
  }

  private async check(taskId: string, watch: Watch) {
    try {
      const state = await this.rpc.watchStatus(taskId, watch.clientId, watch.receipt);
      if (this.tasks.get(taskId) !== watch) return;
      if (state.error && !state.missing) throw new Error(state.error);
      if (watch.receipt && !state.accepted) {
        this.stop(taskId);
        return;
      }
      const notice = state.missing ? "任务记录已不可用。" : notices[state.status ?? ""];
      if (notice && !state.pending_confirmation) {
        if ((state.notify || state.missing) && !state.human_merged &&
            !await this.host.sendConversationMessage(`[Ajia Harness] 任务 ${taskId} ${notice}`)) {
          throw new Error("宿主未接收通知");
        }
        if (this.tasks.get(taskId) === watch) this.stop(taskId);
        return;
      }
      if (!state.pending_confirmation && state.status !== "queued" && state.status !== "running") throw new Error("未知任务状态");
      watch.failures = 0;
    } catch (err) {
      if (this.tasks.get(taskId) !== watch) return;
      if (++watch.failures === 1) this.onChange(taskId, `后台等待将重试：${String(err)}`);
    }
    if (this.tasks.get(taskId) === watch) {
      const delay = Math.min(60000, 5000 * 2 ** Math.min(watch.failures, 4));
      watch.timer = window.setTimeout(() => void this.check(taskId, watch), delay);
    }
  }
}
