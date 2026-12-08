import { t, type MessageKey } from "../i18n";
import { el, taskStatusLabel } from "../markdown";
import type { AiReview, ApprovalRecord, LiveActivity, LiveActivityItem, TaskRecord, TaskUsage, UsageBucket } from "../types";

export interface ApprovalReason {
  kind: "escalation" | "manual";
  label: string;
  text: string;
}

const REVIEW_GATE_LABELS = new Map<string, "prechecks" | "hostVerification" | "reviewGateAi">([
  ["prechecks", "prechecks"],
  ["host_verification", "hostVerification"],
  ["ai_review", "reviewGateAi"],
]);

export function reviewGateReason(approval: ApprovalRecord): string {
  const missing = (approval.missing_gates || []).map((gate) => {
    const key = REVIEW_GATE_LABELS.get(gate);
    return key ? t(key) : gate;
  });
  return t("reviewGatesMissing", { gates: missing.join(t("listSeparator")) || t("reviewGatesFallback") });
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
    (mergeError && t("mergeError", { error: mergeError }));
  if (escalation) return { kind: "escalation", label: t("escalationReason"), text: escalation };

  if (!(approval?.is_pending || approval?.status === "pending" || task.status === "waiting_for_approval")) return null;

  let text = t("manualReview");
  if (approval?.checkpoint_round != null) {
    text = t("checkpointReview", { round: approval.checkpoint_round });
  } else if ((activeReview ?? task.ai_review)?.decision === "awaiting_human_merge") {
    text = t("humanMerge");
  } else if (task.cli_spec && (task.cli_spec.auto_review !== true || task.cli_spec.review_policy?.enabled === false)) {
    text = t("manualReviewOnly");
  }
  return { kind: "manual", label: t("manualReason"), text };
}

const PHASE_LABELS = {
  queued: "queued",
  creating_worktree: "creatingWorktree",
  coding: "coding",
  prechecking: "prechecking",
  commit_preflight: "commitPrechecking",
  verifying: "verifying",
  reviewing: "reviewing",
  waiting_for_approval: "needsReview",
  completed: "completed",
  failed: "failed",
  cancelled: "cancelled",
} as const satisfies Record<LiveActivity["phase"], MessageKey>;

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
    return t("researching");
  }
  return phase && Object.hasOwn(PHASE_LABELS, phase) && !(phase === "coding" && task.kind === "mock")
    ? t(PHASE_LABELS[phase])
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
  clock.title = t("phaseClock");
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
  ledger.setAttribute("aria-label", t("usageLedger"));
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
    ledger.appendChild(el("span", "usage-entry muted", t("roundTime", { time: compactDuration(roundDuration) })));
  }
  return ledger.childElementCount ? ledger : null;
}
