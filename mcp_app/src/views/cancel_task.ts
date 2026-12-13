import { message, t, translateTaskError } from "../i18n";
import { el } from "../markdown";
import type { HarnessRpc } from "../rpc";
import type { TaskRecord } from "../types";

export interface CancelTaskState {
  armed: string | null;
  pending: Set<string>;
}

export function cancelTaskScope(task: Pick<TaskRecord, "task_id" | "rework_count">): string {
  return `${task.task_id}:${task.rework_count ?? 0}`;
}

export function renderCancelTask(
  task: Pick<TaskRecord, "task_id" | "rework_count">,
  state: CancelTaskState,
  cb: {
    rpc: HarnessRpc;
    onRerender: () => void;
    onRefresh: (afterDecision?: boolean) => Promise<void>;
    onFeedback: (tone: "ok" | "danger", text: () => string) => void;
  },
  compact = false,
): HTMLButtonElement {
  const { task_id: taskId } = task;
  const scope = cancelTaskScope(task);
  const pending = state.pending.has(taskId);
  const armed = state.armed === scope;
  const size = compact ? "xs dashboard-action" : "sm";
  const button = el("button", `btn btn-${size} btn-danger${armed ? " is-armed" : ""}`,
    t(pending ? "stoppingTask" : armed ? "confirmStop" : "cancelTask"));
  button.type = "button";
  button.disabled = pending;
  button.addEventListener("keydown", (event) => {
    if (event.repeat && (event.key === "Enter" || event.key === " ")) event.preventDefault();
  });
  button.addEventListener("click", async (event) => {
    event.stopPropagation();
    if (event.detail > 1 || state.pending.has(taskId)) return;
    if (state.armed !== scope) {
      state.armed = scope;
      cb.onRerender();
      return;
    }

    state.armed = null;
    state.pending.add(taskId);
    cb.onRerender();
    try {
      const result = await cb.rpc.cancelTask(taskId);
      if (result.ok && !result.error) {
        cb.onFeedback("ok", message("cancelTaskDone"));
      } else {
        cb.onFeedback("danger", () => t("cancelTaskFailed", {
          error: result.error ? translateTaskError(result.error) : t("unknownError"),
        }));
      }
      await cb.onRefresh(true);
    } catch (err) {
      cb.onFeedback("danger", () => t("cancelTaskFailed", { error: translateTaskError(String(err)) }));
    } finally {
      state.pending.delete(taskId);
      cb.onRerender();
    }
  });
  return button;
}

export function appendCancelWarning(action: HTMLElement, button: HTMLButtonElement, id: string): void {
  const warning = action.appendChild(el("span", "cancel-task-warning", t("cancelTaskWarning")));
  warning.id = id;
  warning.setAttribute("role", "status");
  button.setAttribute("aria-describedby", id);
}
