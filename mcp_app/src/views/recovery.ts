import { message, t, translateTaskError } from "../i18n";
import * as icons from "../icons";
import { el } from "../markdown";
import type { HarnessRpc } from "../rpc";
import type { TaskRecord } from "../types";

type Action = "retry" | "resume";
interface RecoveryCallbacks {
  rpc: HarnessRpc;
  onRerender: () => void;
  onRefresh: (afterDecision?: boolean) => Promise<void>;
  onFeedback: (feedback: { tone: "ok" | "danger"; text: () => string }) => void;
  onOpenRetry?: (taskId: string) => void;
}

// A retry creates a new task. Keep the lock across polling, rerenders and navigation.
const pending = new Map<string, { action: Action; current: RecoveryCallbacks }>();

export function renderRecovery(
  container: HTMLElement,
  task: TaskRecord,
  cb: RecoveryCallbacks,
  options: { compact?: boolean; disabled?: boolean } = {},
): void {
  const id = task.task_id;
  const request = pending.get(id);
  if (request) request.current = cb;
  const append = (action: Action) => {
    const busy = request?.action === action;
    const retry = action === "retry";
    const label = retry ? t("retryTask") : t("resumeTask");
    const classes = options.compact ? "btn btn-xs dashboard-action" : "btn btn-sm icon-label";
    const button = container.appendChild(el("button", classes, options.compact ? label : undefined));
    button.type = "button";
    button.disabled = Boolean(options.disabled || pending.has(id));
    if (options.compact) button.dataset.dashboardFocus = `${action}-${id}`;
    button.title = t(retry ? "retryHint" : "resumeHint");
    button.setAttribute("aria-busy", String(busy));
    const icon = busy ? icons.loader() : retry ? icons.rotateCcw() : icons.play();
    if (busy) icon.classList.add("is-spinning");
    button.appendChild(icon);
    if (!options.compact) button.appendChild(document.createTextNode(label));
    button.addEventListener("click", async (event) => {
      event.stopPropagation();
      if (pending.has(id) || button.disabled) return;
      const operation = { action, current: cb };
      pending.set(id, operation);
      cb.onRerender();
      try {
        const result = await (retry ? cb.rpc.retryTask(id) : cb.rpc.resumeTask(id));
        if (!result.ok || result.error) {
          const error = result.error;
          operation.current.onFeedback({ tone: "danger", text: () => error ? translateTaskError(error) : t("unknownError") });
        } else {
          const taskId = result.task?.task_id || id;
          if (retry && taskId !== id && cb.onOpenRetry && operation.current.onOpenRetry) {
            cb.onOpenRetry(taskId);
            return;
          }
          const text = !operation.current.onOpenRetry
            ? message(retry ? "retriedTask" : "resumedTask", { taskId })
            : message(retry ? "retryQueued" : "resumed");
          operation.current.onFeedback({ tone: "ok", text });
        }
        await operation.current.onRefresh(true);
      } catch (err) {
        operation.current.onFeedback({ tone: "danger", text: () => translateTaskError(String(err)) });
      } finally {
        pending.delete(id);
        operation.current.onRerender();
      }
    });
  };

  append("retry");
  if (!task.pending_cleanup && (task.worktree_path ? task.worktree_exists !== false : task.thread_id)) append("resume");
}
