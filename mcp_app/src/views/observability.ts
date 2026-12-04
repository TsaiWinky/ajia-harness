import { el, taskStatusLabel } from "../markdown";
import type { AiReview, ApprovalRecord, LiveActivity, LiveActivityItem, TaskRecord, TaskUsage, UsageBucket } from "../types";

export const VERDICT_LABELS: Record<string, string> = {
  approve: "建议批准",
  rework: "建议返工",
  escalate: "建议升级人工",
  reject: "建议拒绝",
};
export const RISK_LABELS: Record<string, string> = { low: "低风险", medium: "中风险", high: "高风险" };

export interface ApprovalReason {
  kind: "escalation" | "manual";
  label: string;
  text: string;
}

const REVIEW_GATE_LABELS: Record<string, string> = {
  prechecks: "增量静态预检",
  host_verification: "宿主机验证",
  ai_review: "AI Reviewer 审查",
};

export function reviewGateReason(approval: ApprovalRecord): string {
  const missing = (approval.missing_gates || []).map((gate) => REVIEW_GATE_LABELS[gate] || gate);
  return `前置策略拦截，尚未经过：${missing.join("、") || "验证与审查"}`;
}

export function resolveExplicitEscalationReason(
  task: TaskRecord, approval?: ApprovalRecord | null, activeReview?: AiReview | null
): string | undefined {
  return approval?.escalation_reason?.trim() || activeReview?.escalation_reason?.trim() ||
    task.ai_review?.escalation_reason?.trim() || undefined;
}

export function resolveApprovalReason(
  task: TaskRecord, approval?: ApprovalRecord | null, activeReview?: AiReview | null
): ApprovalReason | null {
  const explicit = resolveExplicitEscalationReason(task, approval, activeReview);
  const mergeError = task.merge_error?.trim();
  const escalation = explicit || (approval?.review_bypassed === true && reviewGateReason(approval)) ||
    (mergeError && `合入失败：${mergeError}`);
  if (escalation) return { kind: "escalation", label: "升级人工原因：", text: escalation };

  if (!(approval?.is_pending || approval?.status === "pending" || task.status === "waiting_for_approval")) return null;

  let text = "等待人工审阅变更并决定是否合并";
  if (approval?.checkpoint_round != null) {
    text = `已回退至第 ${approval.checkpoint_round} 轮检查点，等待人工审阅并决定是否合并`;
  } else if ((activeReview ?? task.ai_review)?.decision === "awaiting_human_merge") {
    text = "后台审查已通过，等待人工确认合并";
  } else if (task.cli_spec && (task.cli_spec.auto_review !== true || task.cli_spec.review_policy?.enabled === false)) {
    text = "未启用自动审查，需人工审阅变更并决定是否合并";
  }
  return { kind: "manual", label: "待定夺原因：", text };
}

const PHASE_LABELS: Record<LiveActivity["phase"], string> = {
  queued: "排队中",
  creating_worktree: "创建隔离工作区",
  coding: "Coder 编码中",
  prechecking: "增量静态预检中",
  commit_preflight: "提交预检中",
  verifying: "宿主机验证中",
  reviewing: "Reviewer 审查中",
  waiting_for_approval: "待定夺",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

export function formatActivitySummary(item: LiveActivityItem, worktree?: string | null): string {
  const { kind, summary, target } = item;
  if ((kind !== "read" && kind !== "edit") || !worktree || !target) return summary;
  const root = worktree.replaceAll("\\", "/").replace(/\/+$/, "");
  const path = target.replaceAll("\\", "/");
  if (!root || !path.startsWith(`${root}/`)) return summary;

  const relative = path.slice(root.length + 1);
  const compact = target.replace(/\s+/g, " ");
  if (summary.includes(compact)) return summary.replace(compact, () => relative);
  // The activity summary can be shortened before the end of the original target.
  const cut = /^(\S+ )(.+)…$/.exec(summary);
  return cut && compact.startsWith(cut[2]) ? cut[1] + relative : summary;
}

export function taskPhaseLabel(task: TaskRecord): string {
  const phase = task.live_activity?.phase;
  if (task.cli_spec?.role === "researcher" && (phase === "coding" || phase === "reviewing")) {
    return "只读调研中";
  }
  return phase && !(phase === "coding" && task.kind === "mock")
    ? PHASE_LABELS[phase] || taskStatusLabel(task.status)
    : taskStatusLabel(task.status);
}

function phaseElapsed(startedAt: number, now: number): string {
  const seconds = Math.max(0, Math.floor(now - startedAt));
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(Math.floor(seconds / 60))}:${pad(seconds % 60)}`;
}

export function renderPhaseClock(startedAt?: number | null): HTMLElement | null {
  if (typeof startedAt !== "number" || !Number.isFinite(startedAt)) return null;
  const clock = el("span", "phase-clock mono", phaseElapsed(startedAt, Date.now() / 1000));
  clock.dataset.phaseStartedAt = String(startedAt);
  clock.title = "当前阶段已耗时";
  return clock;
}

export function updatePhaseClocks(root: HTMLElement): void {
  const now = Date.now() / 1000;
  for (const clock of root.querySelectorAll<HTMLElement>("[data-phase-started-at]")) {
    clock.textContent = phaseElapsed(Number(clock.dataset.phaseStartedAt), now);
  }
}

function compactTokens(n: number): string {
  if (n >= 1_000_000) return `${Number((n / 1_000_000).toFixed(1))}m`;
  if (n >= 1_000) return `${Number((n / 1_000).toFixed(1))}k`;
  return String(n);
}

function compactDuration(sec: number): string {
  if (sec < 1) return "<1s";
  const seconds = Math.floor(sec);
  const minutes = Math.floor(seconds / 60);
  return minutes ? `${minutes}m${String(seconds % 60).padStart(2, "0")}s` : `${seconds}s`;
}

function cachePercent(usage: UsageBucket): string | null {
  return usage.cache_hit_rate == null ? null : `${Math.round(usage.cache_hit_rate * 100)}%`;
}

export function usageBadge(usage?: UsageBucket): string {
  if (!usage) return "";
  const tokens = usage.input_tokens + usage.output_tokens;
  const cache = cachePercent(usage);
  return [
    tokens ? `${compactTokens(tokens)} tok` : "",
    cache ? `${cache} cache` : "",
    usage.duration_sec > 0 ? compactDuration(usage.duration_sec) : "",
  ].filter(Boolean).join(" · ");
}

export function renderUsageLedger(usage?: TaskUsage, roundDuration?: number): HTMLElement | null {
  const ledger = el("div", "usage-ledger");
  ledger.setAttribute("role", "group");
  ledger.setAttribute("aria-label", "Token、缓存与耗时账本");
  for (const [label, bucket] of [["Coder", usage?.coder], ["Reviewer", usage?.reviewer]] as const) {
    if (!bucket) continue;
    const cache = cachePercent(bucket);
    const cost = bucket.cost_usd;
    const details = [
      bucket.input_tokens || bucket.output_tokens || bucket.cached_input_tokens
        ? `${compactTokens(bucket.input_tokens)} in${cache ? ` (${cache} cached)` : ""} · ${compactTokens(bucket.output_tokens)} out`
        : "",
      bucket.duration_sec > 0 ? compactDuration(bucket.duration_sec) : "",
      cost == null ? "" : cost > 0 && cost < 0.01 ? "<$0.01" : `$${cost.toFixed(2)}`,
    ].filter(Boolean);
    if (!details.length) continue;
    const row = ledger.appendChild(el("div", "usage-entry"));
    row.appendChild(el("strong", "", label));
    row.appendChild(el("span", "mono", details.join(" · ")));
  }
  if (roundDuration != null && roundDuration > 0) {
    ledger.appendChild(el("span", "usage-entry muted", `本轮共 ${compactDuration(roundDuration)}`));
  }
  return ledger.childElementCount ? ledger : null;
}
