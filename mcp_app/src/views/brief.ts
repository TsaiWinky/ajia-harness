import type { HostBridge } from "../host";
import {
  getLocale, message, reviewRiskLabel, reviewVerdictLabel, t, translateActivitySummary,
  testAuditLabel, testAuditValue, translateReviewSummary, translateTaskError, type Locale, type MessageKey,
} from "../i18n";
import * as icons from "../icons";
import {
  cleanPrompt,
  el,
  formatDuration,
  formatFullDateTime,
  formatShortTime,
  formatTime,
  formatTime24,
  GOAL_PREVIEW_LENGTH,
  renderLocaleToggle,
  renderRichSummary,
  renderTaskProgress,
  statusTone,
  summarizePrompt,
  taskStatusLabel,
  type FileClickHandler,
} from "../markdown";
import type { HarnessRpc, RollbackRoundParams } from "../rpc";
import type {
  AiReview,
  ApprovalDecision,
  ApprovalRecord,
  BriefPayload,
  HostVerificationResult,
  LiveActivityItem,
  TaskEvent,
  TaskRecord,
  TaskRound,
} from "../types";
import { renderNotice, signInNotice, type Notice } from "./notice";
import { renderRecovery } from "./recovery";
import { appendCancelWarning, cancelTaskScope, renderCancelTask, type CancelTaskState } from "./cancel_task";
import {
  createLazyDiffState, parseDiffStat, renderDiffStatBody, renderDiffStatSummary, renderDiffStatValues,
  renderLazyDiffPanel, type LazyDiffState,
} from "./diff";
import {
  formatActivitySummary,
  renderPhaseClock,
  renderUsageLedger,
  resolveApprovalReason,
  resolveExplicitEscalationReason,
  reviewGateReason,
  taskPhaseLabel,
  type ApprovalReason,
} from "./observability";

const ACTIVITY_LABELS = {
  read: "activityRead",
  edit: "activityEdit",
  command: "activityCommand",
  search: "activitySearch",
  message: "activityMessage",
  review: "activityReview",
  tool: "activityTool",
} as const satisfies Record<LiveActivityItem["kind"], MessageKey>;
const TASK_EVENT_TONES = new Map([
  ["completed", "ok"],
  ["approval_granted", "ok"],
  ["auto_approved", "ok"],
  ["precheck_completed", "ok"],
  ["host_verify_completed", "ok"],
  ["commit_preflight_completed", "ok"],
  ["waiting_for_approval", "warn"],
  ["rework_requested", "warn"],
  ["auto_rework", "warn"],
  ["round_rolled_back", "warn"],
  ["failed", "danger"],
  ["cancelled", "danger"],
  ["merge_failed", "danger"],
  ["approval_rejected", "danger"],
  ["started", "info"],
  ["queued", "info"],
]);

const ACTIVITY_ICON_PATHS: Record<LiveActivityItem["kind"], string> = {
  message: "M4 2.5h8A2.5 2.5 0 0 1 14.5 5v4a2.5 2.5 0 0 1-2.5 2.5H6l-3 2.75v-3A2.5 2.5 0 0 1 1.5 9V5A2.5 2.5 0 0 1 4 2.5Z",
  command: "m2.5 4.5 3.5 3.5-3.5 3.5M8 11.5h5.5",
  edit: "M2.5 13.5l.75-3.5L11 2.25a1.5 1.5 0 0 1 2.12 0l.63.63a1.5 1.5 0 0 1 0 2.12L6 12.75l-3.5.75ZM9.75 3.5l2.75 2.75",
  read: "M4 1.75h5l3.5 3.5v8a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V2.75a1 1 0 0 1 1-1ZM9 1.75v3.5h3.5M5.5 8.5h4.5m-4.5 2.5h4.5",
  search: "M11.5 7a4.5 4.5 0 1 1-9 0 4.5 4.5 0 0 1 9 0Zm-1.3 3.2 3.3 3.3",
  review: "M8 1.75 13 4v3.5c0 3.25-2.25 5.5-5 6.75-2.75-1.25-5-3.5-5-6.75V4l5-2.25ZM5.75 8l1.5 1.5 3-3",
  tool: "M8.2 6.7a3.7 3.7 0 0 1 4.5-4.5l-2.1 2.1 1.8 1.8 2.1-2.1a3.7 3.7 0 0 1-4.5 4.5l-5.3 5.3a1.3 1.3 0 0 1-1.8-1.8l5.3-5.3Z",
};

const QUICK_STEERS = ["presetTests", "presetScope", "presetEdgeCases"] as const;

const DECISION_LABELS = {
  auto_approved: "decisionAutoApproved",
  awaiting_human_merge: "decisionHumanMerge",
  auto_rework: "decisionAutoRework",
  escalated: "decisionEscalated",
  pending: "needsReview",
  approved: "decisionApproved",
  rejected: "decisionRejected",
  rework: "decisionRework",
  continued: "decisionContinued",
  expired: "decisionExpired",
} as const;

function approvalDecisionLabel(status: string): string {
  return Object.hasOwn(DECISION_LABELS, status) ? t(DECISION_LABELS[status as keyof typeof DECISION_LABELS]) : status;
}

const APPROVAL_STAMP_VERDICTS = new Map([
  ["approved", { zh: ["APPROVED", "已批准"], en: ["MERGED", "APPROVED"], tone: "ok" }],
  ["approved_completion", { zh: ["APPROVED", "已批准"], en: ["COMPLETED", "APPROVED"], tone: "ok" }],
  ["auto_approved", { zh: ["AUTO PASS", "自动批准"], en: ["AI REVIEW", "AUTO PASS"], tone: "ok" }],
  ["continued", { zh: ["CONTINUED", "已放行"], en: ["RELEASED", "CONTINUED"], tone: "ok" }],
  ["rework", { zh: ["REWORK", "已转返工"], en: ["ROUND", "REWORK"], tone: "warn" }],
  ["rejected", { zh: ["REJECTED", "已否定"], en: ["DISCARDED", "REJECTED"], tone: "danger" }],
  ["expired", { zh: ["EXPIRED", "已过期"], en: ["TIMEOUT", "EXPIRED"], tone: "muted" }],
]);

const APPROVAL_STEPS = {
  approve: { button: "merging", active: "mergeInProgress", outcome: "mergeDone" },
  rework: { button: "requestingRework", active: "reworkInProgress", outcome: "reworkDone" },
  reject: { button: "discarding", active: "discardInProgress", outcome: "discardDone" },
  continue_review: { button: "continuing", active: "continueInProgress", outcome: "continueDone" },
} as const satisfies Record<ApprovalDecision, Record<"button" | "active" | "outcome", MessageKey>>;
const APPROVE_COMPLETION_STEPS = {
  button: "approvingCompletion", active: "approvingCompletion", outcome: "approvalCompletionDone",
} as const;

function isZeroDiffApproval(round: TaskRound, approval: ApprovalRecord): boolean {
  return round.completion_evidence?.zero_diff ??
    Boolean(approval.snapshot && approval.changed_files?.length === 0 && !approval.diff_stat);
}

function visibleApprovalStatus(approval: ApprovalRecord): string {
  return approval.is_pending === false && approval.status === "pending" ? "expired" : approval.status;
}

export interface BriefViewState {
  taskId: string;
  payload: BriefPayload | null;
  inlineMode: boolean;
  goalExpanded: boolean;
  activeTab: "overview" | "diff" | "activity";
  diffStatOpen: boolean;
  selectedRound: "latest" | number;
  checkScope: string;
  checkOpen: Record<string, boolean>;
  showRawEvents: boolean;
  reworkOpen: boolean;
  steerDraft: string;
  rejectApprovalId: string | null;
  syncError: string | null;
  cancel: CancelTaskState;
  skipReviewApprovalId: string | null;
  rollbackAction: "rework" | "prepare_approval" | null;
  rollbackDraft: string;
  rollbackRequest: RollbackRoundParams | null;
  submitting: boolean;
  submittingAction: ApprovalDecision | null;
  submittingFromDrawer: boolean;
  submittingPhase: "resolving" | "settled" | null;
  settledFeedback: { tone: "ok" | "warn"; text: () => string } | null;
  animateResolved: boolean;
  feedback: Notice | null;
  diffState: LazyDiffState | null;
}

export function createBriefViewState(
  taskId: string,
  payload: BriefPayload | null,
  inlineMode: boolean
): BriefViewState {
  return {
    taskId,
    payload,
    inlineMode,
    goalExpanded: false,
    activeTab: "overview",
    diffStatOpen: false,
    selectedRound: "latest",
    checkScope: "",
    checkOpen: {},
    showRawEvents: false,
    reworkOpen: false,
    steerDraft: "",
    rejectApprovalId: null,
    syncError: null,
    cancel: { armed: null, pending: new Set() },
    skipReviewApprovalId: null,
    rollbackAction: null,
    rollbackDraft: "",
    rollbackRequest: null,
    submitting: false,
    submittingAction: null,
    submittingFromDrawer: false,
    submittingPhase: null,
    settledFeedback: null,
    animateResolved: false,
    feedback: null,
    diffState: null,
  };
}

export function renderInlineTaskStatus(task: TaskRecord, onExpand: () => void): HTMLElement {
  const bar = el("div", "inline-task-bar");
  const status = bar.appendChild(el("div", "inline-task-status"));
  status.setAttribute("role", "status");
  const title = status.appendChild(el("strong", "inline-task-title", task.label || task.task_id));
  title.title = task.label ? `${task.label} · ${task.task_id}` : task.task_id;
  status.appendChild(el("span", `pill status-pill ${statusTone(task.status)}`, taskPhaseLabel(task)));

  const activity = task.live_activity;
  const startedAt = activity?.phase_started_at ?? task.created_at;
  const elapsed = typeof startedAt === "number" && Number.isFinite(startedAt)
    ? t("elapsed", { time: formatDuration(Date.now() / 1000 - startedAt) }) : "";
  const action = activity?.current_action;
  const details = [elapsed, action ? translateActivitySummary(action) : ""].filter(Boolean).join(" · ");
  if (details) {
    status.appendChild(el("span", "inline-task-detail muted", details)).title = details;
  }
  const expand = bar.appendChild(el("button", "btn btn-xs", t("expandBrief")));
  expand.type = "button";
  expand.addEventListener("click", onExpand);
  return bar;
}

function renderGoal(
  root: HTMLElement,
  prompt: string | undefined,
  state: BriefViewState,
  onFileClick: FileClickHandler
) {
  const card = root.appendChild(el("section", "card"));
  card.appendChild(el("h2", "card-title", t("taskGoal")));
  const body = card.appendChild(el("div", "rich-text"));
  const full = cleanPrompt(prompt);
  if (Array.from(full).length <= GOAL_PREVIEW_LENGTH) {
    renderRichSummary(body, full, onFileClick);
    return;
  }

  body.id = "brief-goal-body";
  const toggle = card.appendChild(el("button", "goal-toggle"));
  toggle.type = "button";
  toggle.setAttribute("aria-controls", body.id);
  toggle.appendChild(icons.chevronDown());
  const preview = summarizePrompt(prompt);
  const update = () => {
    renderRichSummary(body, state.goalExpanded ? full : preview, onFileClick);
    body.classList.toggle("is-clamped", !state.goalExpanded);
    const label = state.goalExpanded ? t("collapseGoal") : t("expandGoal");
    toggle.title = label;
    toggle.setAttribute("aria-label", label);
    toggle.setAttribute("aria-expanded", String(state.goalExpanded));
  };
  toggle.addEventListener("click", () => {
    state.goalExpanded = !state.goalExpanded;
    update();
  });
  update();
}

function isRawEvent(ev: TaskEvent): boolean {
  return (
    ev.event_type === "cli_event" ||
    ev.event_type === "reviewer_event" ||
    /^CLI event #/.test(ev.message || "")
  );
}

function resolveRound(task: TaskRecord, approval: ApprovalRecord | null, selected: "latest" | number) {
  const rounds = (task.rounds || [])
    .filter((r): r is TaskRound => Number.isInteger(r?.round))
    .sort((a, b) => a.round - b.round);
  const latest = rounds.at(-1);
  const currentNum = (approval?.status !== "rework" && approval?.checkpoint_round) ||
    (Number.isInteger(task.rework_count) ? (task.rework_count as number) + 1 : latest?.round || 1);
  const current: TaskRound =
    rounds.find((r) => r.round === currentNum) || {
      round: currentNum,
      rework_count: task.rework_count,
      coder_summary: !latest ? task.final_message : null,
      steering_instruction: task.steering_messages?.at(-1)?.instruction,
      changed_files: approval?.changed_files,
      diff_stat: approval?.diff_stat,
      host_verification: task.active_round_host_verification ?? (!latest ? task.host_verification || task.ai_review?.host_verification : null),
      prechecks: task.active_round_prechecks ?? (!latest ? task.ai_review?.prechecks : null),
      commit_preflight: task.active_round_commit_preflight ?? (!latest ? task.ai_review?.commit_preflight : null),
      ai_review: !latest ? task.ai_review : null,
      completion_evidence: task.active_round_completion_evidence ?? (!latest ? task.completion_evidence : undefined),
      outcome: task.status,
      usage: task.active_round_usage,
      stage_finished_at: task.active_round_stage_finished_at,
    };
  const active =
    selected === "latest"
      ? current
      : rounds.find((r) => r.round === selected) || current;
  return { rounds, active, current, isCurrent: active.round === currentNum, hasOtherRounds: rounds.some((r) => r.round !== currentNum) };
}

type PipelineState = "done" | "current" | "warn" | "stopped" | "idle";
const PIPELINE_ICONS: Partial<Record<PipelineState, () => SVGSVGElement>> = {
  done: icons.check,
  warn: icons.alertTriangle,
  stopped: icons.x,
};

function renderActivityIcon(kind: LiveActivityItem["kind"]): SVGSVGElement {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("width", "14.5");
  svg.setAttribute("height", "14.5");
  svg.setAttribute("viewBox", "0 0 16 16");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.5");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("fill", "none");
  svg.setAttribute("aria-hidden", "true");

  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", ACTIVITY_ICON_PATHS[kind]);
  svg.appendChild(path);
  return svg;
}

function pairActivityCommand(end: LiveActivityItem, start?: LiveActivityItem) {
  if (end.kind !== "command" || start?.kind !== "command" || end.source !== start.source) return null;
  const endBody = /^命令结束 (\S.*)$/.exec(end.summary)?.[1];
  const startBody = /^执行命令 (\S.*)$/.exec(start.summary)?.[1];
  if (!endBody || !startBody) return null;
  const sharedTarget = end.target && end.target === start.target ? end.target : null;
  if (endBody !== startBody && !sharedTarget) return null;

  const duration = end.ts - start.ts;
  return {
    text: sharedTarget ?? startBody,
    duration: Number.isFinite(end.ts) && Number.isFinite(start.ts) && Number.isFinite(duration) && duration >= 0
      ? duration : null,
  };
}

function sameFileEdit(item: LiveActivityItem, next?: LiveActivityItem): boolean {
  return item.kind === "edit" && next?.kind === "edit" && !!item.target && item.target === next.target
    && item.source === next.source && item.summary === next.summary && !/ 等 \d+ 个文件/.test(item.summary)
    && Number.isFinite(item.ts) && Number.isFinite(next.ts) && Math.floor(item.ts) === Math.floor(next.ts);
}

function renderLiveActivity(task: TaskRecord, isLive: boolean): HTMLElement {
  const activity = task.live_activity;
  const recent = [...(activity?.recent ?? [])].sort((a, b) => b.seq - a.seq);
  const card = el("section", "card live-activity");
  const top = card.appendChild(el("div", "row-between"));
  top.appendChild(el("h2", "card-title", t("liveActivity")));
  const status = top.appendChild(el("div", "pill-row"));
  const tone = statusTone(task.status);
  status.appendChild(el("span", `pill status-pill ${tone}${isLive ? " is-live" : ""}`, taskPhaseLabel(task)));
  const clock = isLive ? renderPhaseClock(activity?.phase_started_at) : null;
  if (clock) status.appendChild(clock);

  const action = activity?.current_action;
  const firstCommand = recent.length ? pairActivityCommand(recent[0], recent[1]) : null;
  if (action && (isLive || (action !== recent[0]?.summary && action !== firstCommand?.text))) {
    const latest = recent[0];
    const displayAction = action === latest?.summary ? formatActivitySummary(latest, task.worktree_path) : action;
    const line = card.appendChild(el("p", "live-action", translateActivitySummary(displayAction)));
    if (displayAction !== action && latest?.target) line.title = latest.target;
  }
  if (!recent.length) {
    card.appendChild(el("p", "live-action muted", t("awaitingActivity")));
    return card;
  }
  const list = card.appendChild(el("ol", "live-event-list"));
  list.setAttribute("aria-label", t("recentActivity"));
  for (let index = 0; index < recent.length; index += 1) {
    const item = recent[index];
    const command = index === 0 ? firstCommand : pairActivityCommand(item, recent[index + 1]);
    if (command) index += 1;
    let repeats = 1;
    while (sameFileEdit(item, recent[index + 1])) {
      index += 1;
      repeats += 1;
    }
    const kind = Object.hasOwn(ACTIVITY_LABELS, item.kind) ? item.kind : null;
    const label = kind ? t(ACTIVITY_LABELS[kind]) : t("activity");
    const source = item.source === "system" ? t("activitySystem")
      : item.source === "coder" ? "Coder" : item.source === "reviewer" ? "Reviewer" : item.source;
    const commandStart = item.kind === "command" && item.summary.startsWith("执行命令 ");
    const row = list.appendChild(el("li", `live-event${commandStart ? " is-command-start" : ""}`));
    const rail = row.appendChild(el("span", "live-event-rail"));
    const icon = rail.appendChild(el("span", `live-event-icon kind-${item.kind}`));
    icon.title = `${label} · ${source}`;
    icon.setAttribute("role", "img");
    icon.setAttribute("aria-label", label);
    icon.appendChild(renderActivityIcon(kind ?? "tool"));

    const detail = row.appendChild(el("span", "live-event-detail"));
    detail.appendChild(el("span", `live-event-source${item.source === "reviewer" ? " is-reviewer" : ""}`, source));
    const summaryText = command
      ? t("pairedCommand", { command: command.text })
      : translateActivitySummary(formatActivitySummary(item, task.worktree_path));
    const summary = detail.appendChild(el("span", `live-event-summary${kind === "command" ? " mono is-command" : ""}`, summaryText));
    if (item.target) summary.title = item.target;
    if (repeats > 1) {
      const count = detail.appendChild(el("span", "live-event-repeat mono", `×${repeats}`));
      count.title = t("repeatEdit", { count: repeats });
    }
    if (command?.duration != null) {
      detail.appendChild(el("span", "live-event-duration mono", `${command.duration.toFixed(1)}s`));
    }

    const time = row.appendChild(el("time", "live-event-time muted mono", formatTime24(item.ts)));
    const fullTime = formatFullDateTime(item.ts);
    if (fullTime) time.title = fullTime;
  }
  return card;
}

function renderPipeline(
  task: TaskRecord,
  approval: ApprovalRecord | null,
  { rounds, active, isCurrent }: ReturnType<typeof resolveRound>
): HTMLElement {
  const pipeline = el("ol", "pipeline");
  pipeline.setAttribute("aria-label", t("executionStages"));
  const step = (label: string, state: PipelineState, detail: string, ts?: number, current = state === "current") => {
    const item = pipeline.appendChild(el("li", `pipeline-step step-${state}`));
    if (current) item.setAttribute("aria-current", "step");
    let shortTime = "";
    if (!current && state !== "current" && state !== "idle") {
      const epoch = ts === 0 ? new Date(0) : undefined;
      shortTime = epoch?.toTimeString().slice(0, 5) ?? formatShortTime(ts);
      if (shortTime) {
        const exactTime = epoch?.toLocaleTimeString([], {
          hour: "2-digit", minute: "2-digit", second: "2-digit",
        }) ?? formatTime(ts);
        item.title = t("stageCompletion", { label, detail, time: exactTime });
      }
    }
    const icon = item.appendChild(el("span", "pipeline-icon"));
    icon.setAttribute("aria-hidden", "true");
    const renderIcon = PIPELINE_ICONS[state];
    if (renderIcon) icon.appendChild(renderIcon());
    const text = item.appendChild(el("span", "pipeline-text"));
    text.appendChild(el("strong", "", label));
    const description = text.appendChild(el("span", "pipeline-detail mono"));
    description.appendChild(el("span", "pipeline-status", detail.replaceAll(" · ", " ·\u00a0")));
    if (shortTime) description.appendChild(el("time", "pipeline-time", shortTime));
  };

  const outcome = isCurrent ? task.status : active.outcome;
  const queued = outcome === "queued";
  const running = outcome === "running";
  const stopped = outcome === "failed" || outcome === "cancelled";
  const completed = outcome === "completed" || outcome === "auto_approved";
  const events = task.events || [];
  const approvalHistory = task.approval_history ?? [];
  const roundApprovals = isCurrent ? [] : approvalHistory.filter((entry) => entry.round === active.round);
  const roundRework = roundApprovals.findLast((entry) => entry.status === "rework");
  const reworkEvent = !isCurrent && events.findLast((event, index) => {
    const rollback = event.event_type === "round_rolled_back" && event.data?.mode === "rework";
    if (!rollback && event.event_type !== "rework_requested") return false;
    const approvalId = rollback ? event.data?.previous_approval_id : event.data?.approval_id;
    if (typeof approvalId === "string") {
      const resolved = approvalHistory.find((entry) => entry.approval_id === approvalId);
      if (resolved) return resolved.round === active.round && resolved.status === "rework";
      const restoredRound = events.findLast((earlier, earlierIndex) => earlierIndex < index &&
        earlier.event_type === "round_rolled_back" && earlier.data?.approval_id === approvalId
      )?.data?.target_round;
      if (typeof restoredRound === "number") return restoredRound === active.round;
    }
    // A direct rollback closes the approval of the round being left.
    return (event.data?.rework_count ?? (rollback ? event.data?.target_round : undefined)) === active.round;
  });
  const reworked = outcome === "auto_rework" || outcome === "rework_requested" ||
    (!isCurrent && outcome === "waiting_for_approval" && Boolean(roundRework || reworkEvent));
  const previousEnd = rounds.find((round) => round.round === active.round - 1)?.finished_at;
  const roundEvents = !queued && (isCurrent || active.finished_at != null)
    ? events.filter(({ timestamp }) =>
        (previousEnd == null || (timestamp ?? 0) > previousEnd) &&
        (active.finished_at == null || (timestamp != null && timestamp <= active.finished_at))
      )
    : [];
  const precheckStarted = (isCurrent && task.live_activity?.phase === "prechecking")
    || roundEvents.some((event) => event.event_type === "precheck_started");
  const prechecks = active.prechecks ?? active.ai_review?.prechecks;
  const commitPreflight = active.commit_preflight ?? active.ai_review?.commit_preflight;
  const commitPreflightStarted = (isCurrent && task.live_activity?.phase === "commit_preflight")
    || roundEvents.some((event) => event.event_type === "commit_preflight_started");
  const verifyStarted = roundEvents.some((event) => event.event_type === "host_verify_started");
  const verifyFinished = roundEvents.findLast((event) => event.event_type === "host_verify_completed");
  const verification = active.host_verification ?? active.ai_review?.host_verification;
  const evidence = active.completion_evidence;
  const stale = (verification?.snapshot_matches ?? verifyFinished?.data?.snapshot_matches) === false;
  const passed = evidence?.host_verified === undefined
    ? verification?.all_passed ?? verifyFinished?.data?.all_passed : evidence.host_verified;
  const review = active.ai_review;
  const verdict = review?.verdict ?? evidence?.reviewer_verdict ?? undefined;
  const audit = evidence?.test_audit_passed === undefined ? testAuditValue(review) : evidence.test_audit_passed;
  const readOnly = (task.cli_spec?.role === "reviewer" || task.cli_spec?.sandbox === "read-only")
    && !task.worktree_path && !task.worktree_branch && !approval?.changed_files?.length
    && !rounds.some((round) => round.changed_files?.length);
  const reviewReported = Boolean(verdict || review?.summary || review?.risk_level || audit != null);
  const reviewerStarted = (isCurrent && task.live_activity?.phase === "reviewing")
    || roundEvents.some((event) => event.event_type === "reviewer_event");
  const policyOnly = !reviewReported && review?.decision === "escalated";
  const stages = active.stage_finished_at;
  const coderFinishedAt = typeof stages?.coder === "number" && Number.isFinite(stages.coder) ? stages.coder : undefined;
  const executionDone = Boolean(
    prechecks || precheckStarted || commitPreflight || commitPreflightStarted || verification || verifyStarted || verifyFinished ||
    reviewReported || reviewerStarted || policyOnly ||
    completed || reworked || outcome === "waiting_for_approval" || (running && coderFinishedAt != null)
  );

  const dispatchAt = stages?.dispatch ?? (active.round === 1 ? task.created_at : active.started_at);
  const coderAt = coderFinishedAt ?? ((executionDone || stopped)
    ? roundEvents.find((event) => event.timestamp != null &&
        ["precheck_started", "commit_preflight_started", "host_verify_started"].includes(event.event_type ?? ""))?.timestamp
      ?? roundEvents.findLast((event) => event.event_type === "cli_event")?.timestamp
    : undefined);
  const precheckAt = stages?.precheck ?? roundEvents.findLast((event) => event.event_type === "precheck_completed")?.timestamp;
  const commitPreflightAt = stages?.commit_preflight
    ?? roundEvents.findLast((event) => event.event_type === "commit_preflight_completed")?.timestamp;
  const verifyAt = stages?.verify ?? verifyFinished?.timestamp;
  const reviewerAt = stages?.reviewer ?? roundEvents.findLast((event) => event.event_type === "reviewer_event")?.timestamp
    ?? (readOnly && completed ? active.finished_at : undefined);
  const approvalStatus = approval && visibleApprovalStatus(approval);
  const approvalDecision = isCurrent && approval
    ? approvalHistory.find((entry) => entry.approval_id === approval.approval_id) : undefined;
  // Legacy rollback records retain the rework approval after advancing the round counter.
  const approvalRound = approvalDecision?.round ?? approval?.checkpoint_round ??
    (approvalStatus === "rework" ? task.rework_count : active.round);
  const showsApprovalDecision = isCurrent && approvalRound === active.round &&
    !(stopped && approval?.status === "pending") &&
    approvalStatus && approvalStatus !== "pending" && approvalStatus !== "continued";
  const roundDecision = reworked ? roundRework : roundApprovals.findLast((entry) => entry.status !== "continued");
  const decision = showsApprovalDecision ? approvalDecision : roundDecision;
  const decisionAt = decision?.resolved_at ?? stages?.decision ??
    (showsApprovalDecision ? approval?.resolved_at : undefined) ??
    (reworked && reworkEvent ? reworkEvent.timestamp : undefined) ??
    (active.outcome !== "waiting_for_approval" && (completed || outcome === "auto_rework") ? active.finished_at : undefined);

  const dispatchDetail = isCurrent ? taskPhaseLabel(task) : t("queued");
  step(t("dispatch"), queued ? "current" : "done", queued ? dispatchDetail : t("dispatched"), dispatchAt);
  if (!readOnly || evidence?.process_exit_ok != null) {
    const label = !readOnly && task.kind === "cli_exec" ? "Coder" : t("executeTask");
    const detail = evidence?.process_exit_ok === true ? t("processExitOk") : t("ended");
    if (evidence?.process_exit_ok === false) step(label, "warn", t("processExitFailed"), coderAt);
    else if (executionDone || evidence?.process_exit_ok === true) step(label, "done",
      evidence?.zero_diff === true ? `${detail} · ${t("zeroDiff")}` : detail, coderAt);
    else if (running) step(label, "current", t("running"));
    else if (stopped) step(label, "stopped", t("interrupted"), coderAt);
    else step(label, "idle", t("awaitingExecution"));
  }
  if (prechecks) {
    step(t("prechecks"), prechecks.all_passed ? "done" : "warn",
      t("checkCounts", { passed: prechecks.passed_count, failed: prechecks.failed_count }), precheckAt);
  } else if (precheckStarted && (running || stopped)) {
    step(t("prechecks"), stopped ? "stopped" : "current", stopped ? t("interrupted") : t("precheckRunning"));
  }
  if (commitPreflight) {
    const detail = commitPreflight.all_passed ? t("passedState") : commitPreflight.action === "escalate" ? t("requiresAttention") : t("didNotPass");
    step(t("commitPreflight"), commitPreflight.all_passed ? "done" : "warn", detail, commitPreflightAt);
  } else if (commitPreflightStarted && (running || stopped)) {
    step(t("commitPreflight"), stopped ? "stopped" : "current", stopped ? t("interrupted") : t("precheckRunning"));
  }
  if ((!readOnly && task.kind === "cli_exec") || verification || verifyStarted || verifyFinished || passed != null) {
    const policyVerifyCommands = task.cli_spec?.review_policy?.verify_commands;
    const repoVerifyCommands = task.cli_spec?.review_policy?.repo_verify_commands as Record<string, unknown> | undefined;
    const repoCommands = repoVerifyCommands?.[task.cli_spec?.repo_root ?? ""];
    const verifyConfigured = Boolean(
      task.cli_spec?.verify_commands?.length ||
      (Array.isArray(policyVerifyCommands) && policyVerifyCommands.length) ||
      (Array.isArray(repoCommands) && repoCommands.length)
    );
    const verifyBypassed = Boolean(
      (isCurrent && approval?.review_bypassed && approval.missing_gates?.includes("host_verification")) || policyOnly
    );
    const verifyNotConfigured = task.cli_spec?.auto_review !== true && !verifyConfigured;
    const verifyPassedThrough = !queued && !running && !stopped && !verifyBypassed;
    if (stale) step(t("verification"), "warn", t("staleHostVerification"), verifyAt);
    else if (passed === true) step(t("verification"), "done", t("passedState"), verifyAt);
    else if (passed === false) step(t("verification"), "warn", t("didNotPass"), verifyAt);
    else if (verifyStarted && !reviewerStarted && !verifyFinished && running) step(t("verification"), "current", t("verificationRunning"));
    else if (verifyStarted && !reviewerStarted && !verifyFinished && stopped) step(t("verification"), "stopped", t("interrupted"));
    else if (verifyNotConfigured && !verifyBypassed) step(t("verification"), "idle", t("skipped"));
    else if (queued || running) step(t("verification"), "idle", t("awaitingVerification"));
    else if (verifyPassedThrough) step(t("verification"), "idle", t("skipped"));
    else step(t("verification"), "idle", t("notRun"));
  }
  if (policyOnly) {
    step(t("policyGate"), "warn", t("escalated"));
  } else if (readOnly || reviewReported || reviewerStarted || task.cli_spec?.auto_review === true) {
    const research = readOnly && task.cli_spec?.role === "researcher";
    const stage = research ? t("research") : "Reviewer";
    if (reviewReported || (readOnly && completed)) {
      step(stage, (verdict && verdict !== "approve") || audit === false ? "warn" : "done",
        [reviewVerdictLabel(verdict) || t("ended"), testAuditLabel(audit)].filter(Boolean).join(" · "), reviewerAt);
    } else if (running && (reviewerStarted || readOnly)) {
      step(stage, "current", research ? t("researchRunning") : t("reviewRunning"));
    } else if (stopped && (reviewerStarted || readOnly)) {
      step(stage, "stopped", t("interrupted"), reviewerAt);
    } else {
      const awaiting = queued || running;
      step(stage, "idle", research ? t(awaiting ? "awaitingResearch" : "researchNotRun")
        : t(awaiting ? "awaitingReview" : "reviewNotRun"));
    }
  }

  if (showsApprovalDecision) {
    step(approvalStatus === "approved" ? t("finishStep") : t("manualApproval"),
      approvalStatus === "approved" ? "done" : "stopped",
      review?.decision === "auto_approved" ? t("decisionAutoApproved") : approvalDecisionLabel(approvalStatus),
      decisionAt);
  } else if (reworked) {
    step(t("reworkStep"), "warn", t("enteredRework"), decisionAt);
  } else if (outcome === "waiting_for_approval") {
    step(t("manualApproval"), "warn", isCurrent ? t("awaitingYourReview") : t("priorApproval"), decisionAt, isCurrent);
  } else if (completed) {
    step(t("finishStep"), "done", t("executionEnded"), decisionAt);
  } else if (stopped) {
    const wasWaiting = active.outcome === "waiting_for_approval";
    const restoredApproval = isCurrent && approval?.status === "pending" && approval.checkpoint_round === active.round;
    let stoppedAt = stages?.decision;
    if (outcome === "cancelled" && (wasWaiting || restoredApproval)) {
      const approvalEvent = approval && events.findLast(({ event_type, data, timestamp }) =>
        timestamp != null && data?.approval_id === approval.approval_id && (restoredApproval
          ? event_type === "round_rolled_back" && data.mode === "prepare_approval"
          : event_type === "waiting_for_approval")
      );
      const waitingAt = Math.max(
        restoredApproval ? 0 : active.finished_at ?? 0, approval?.created_at ?? 0, approvalEvent?.timestamp ?? 0,
      );
      stoppedAt = events.findLast(({ event_type, timestamp }) =>
        event_type === "cancelled" && timestamp != null && waitingAt > 0 && timestamp > waitingAt
      )?.timestamp;
    } else if (!wasWaiting) {
      stoppedAt ??= active.finished_at;
    }
    step(t("executionEnded"), "stopped", taskStatusLabel(outcome), stoppedAt);
  } else {
    step(readOnly ? t("finishStep") : t("manualApproval"), "idle", t("awaitingAction"));
  }
  return pipeline;
}

function formatVerifyContext(taskId: string, results: HostVerificationResult[]): string {
  const commands = results.map((r) => {
    const cmd = Array.isArray(r.command) ? r.command.join(" ") : r.command;
    const status = r.cancelled ? "cancelled" : r.timed_out ? "timed_out" : r.passed ? "passed" : "failed";
    return [
      `command: ${cmd}`,
      `status: ${status} (returncode=${r.returncode ?? "null"})`,
      "output_tail:",
      (r.output_tail || "(no output)").slice(-3600),
    ].join("\n");
  });
  return [`[Ajia Harness Host Verification] task_id=${taskId}`, ...commands].join("\n\n");
}

function formatReviewContext(taskId: string, review: AiReview): string {
  const parts = [
    `[Ajia Harness AI Review] task_id=${taskId}`,
    `verdict=${review.verdict || "unknown"} decision=${review.decision || "unknown"} risk=${review.risk_level || "unknown"}`,
  ];
  const audit = testAuditValue(review);
  if (audit !== undefined) parts.push(`test_audit_passed=${audit}`);
  if (review.summary) parts.push(`summary:\n${review.summary}`);
  if (review.escalation_reason) parts.push(`escalation_reason:\n${review.escalation_reason}`);
  if (review.rework_instruction) parts.push(`rework_instruction:\n${review.rework_instruction}`);
  const out = parts.join("\n");
  return out.length > 4000 ? out.slice(0, 4000) + "\n... [truncated]" : out;
}

function renderApprovalReason(container: HTMLElement, reason: ApprovalReason, isPending = false): void {
  const manual = reason.kind === "manual";
  const alert = container.appendChild(el("div", `alert escalation-callout ${manual ? "is-manual" : "warn"}`));
  if (isPending && !manual) alert.setAttribute("role", "alert");
  alert.appendChild(el("span", "escalation-icon")).appendChild(manual ? icons.infoCircle() : icons.alertTriangle());
  const message = alert.appendChild(el("div"));
  message.appendChild(el("strong", "", reason.label));
  message.appendChild(document.createTextNode(reason.text.split("\n").map((line) => translateTaskError(line)).join("\n")));
}

type CheckTone = "ok" | "warn" | "danger" | "muted";

const CHECK_ICONS: Record<CheckTone, () => SVGSVGElement> = {
  ok: icons.checkCircle, warn: icons.alertTriangle, danger: icons.xCircle, muted: icons.infoCircle,
};

function checkDuration(seconds?: number): string {
  return seconds != null && Number.isFinite(seconds) && seconds >= 0
    ? `${Number(seconds.toFixed(2))}s` : "";
}

function sumCheckDurations(results: { duration_sec?: number }[]): number {
  return results.reduce((total, result) => {
    const seconds = result.duration_sec;
    return seconds != null && Number.isFinite(seconds) && seconds > 0 ? total + seconds : total;
  }, 0);
}

function resultStatus(result: Omit<HostVerificationResult, "command">): string {
  return result.cancelled ? t("cancelled") : result.timed_out ? t("timedOut") : result.passed ? t("passed") : t("failed");
}

function renderCheckResult(
  body: HTMLElement,
  title: string,
  result: Omit<HostVerificationResult, "command">,
  matchedFiles?: string[],
  attach?: HTMLButtonElement
): void {
  const entry = body.appendChild(el("div", "check-result"));
  const head = entry.appendChild(el("div", "check-result-head"));
  head.appendChild(el("strong", "check-command mono", title));
  const tone = result.cancelled || result.timed_out ? "warn" : result.passed ? "ok" : "danger";
  const status = head.appendChild(el("span", `pill check-badge ${tone}`));
  status.append(CHECK_ICONS[tone](), document.createTextNode(resultStatus(result)));
  const meta = [
    result.returncode != null ? t("exitCode", { code: result.returncode }) : "",
    checkDuration(result.duration_sec),
  ].filter(Boolean).join(" · ");
  if (meta) head.appendChild(el("span", "muted mono", meta));
  if (attach) head.appendChild(attach);
  if (matchedFiles) entry.appendChild(el("div", "muted small", t("matchedFiles", { files: matchedFiles.join(t("listSeparator")) })));
  entry.appendChild(el("pre", "raw-pre", result.output_tail || t("noOutput")));
}

function renderChecksCard(
  container: HTMLElement,
  taskId: string,
  active: TaskRound,
  openRows: BriefViewState["checkOpen"],
  host: HostBridge,
  onFileClick: FileClickHandler,
  onNotice: (tone: "ok" | "danger", text: () => string) => void
): void {
  const prechecks = active.prechecks ?? active.ai_review?.prechecks;
  const preflight = active.commit_preflight ?? active.ai_review?.commit_preflight;
  const verification = active.host_verification ?? active.ai_review?.host_verification;
  const evidence = active.completion_evidence;
  const hostPassed = evidence?.host_verified === undefined ? verification?.all_passed : evidence.host_verified;
  const hasAudit = Boolean(evidence?.reviewer_verdict || evidence?.test_audit_passed != null);
  const review = active.ai_review ?? (hasAudit ? {
    verdict: evidence?.reviewer_verdict ?? undefined, test_audit_passed: evidence?.test_audit_passed,
  } : undefined);
  const audit = evidence?.test_audit_passed === undefined ? testAuditValue(review) : evidence.test_audit_passed;
  // A review envelope can carry check results without a review or policy decision.
  const hasReview = Boolean(review && (review.verdict || review.summary || review.decision ||
    review.risk_level || audit != null || review.escalation_reason || review.rework_instruction));
  if (!prechecks && !preflight && !verification && hostPassed == null && !hasReview) return;

  const card = container.appendChild(el("section", "brief-section checks-card"));
  card.appendChild(el("h3", "brief-section-title", t("automatedChecks")));
  const list = card.appendChild(el("div", "check-list"));

  const attachButton = (label: string, getText: () => string) => {
    const button = el("button", "btn btn-xs", t("attachCheck"));
    button.type = "button";
    button.setAttribute("aria-label", t("attachLabel", { label }));
    button.addEventListener("click", async (event) => {
      event.preventDefault();
      event.stopPropagation();
      try {
        if (await host.attachModelContext(label, getText())) {
          onNotice("ok", message("attachedCheck", { label }));
        }
      } catch (error) {
        onNotice("danger", message("attachError", { error: String(error) }));
      }
    });
    return button;
  };

  const addRow = (key: string, title: string, options: {
    label: string;
    tone: CheckTone;
    defaultOpen: boolean;
    duration?: number;
    getText: () => string;
  }): HTMLElement => {
    const row = list.appendChild(el("details", `check-row tone-${options.tone}`));
    row.open = openRows[key] ?? options.defaultOpen;
    let lastOpen = row.open;
    row.addEventListener("toggle", () => {
      // Setting the initial open state can also dispatch a toggle event.
      if (row.open === lastOpen) return;
      lastOpen = row.open;
      openRows[key] = row.open;
    });

    const summary = row.appendChild(el("summary", "check-summary"));
    const main = summary.appendChild(el("span", "check-main"));
    main.appendChild(el("span", "check-icon")).appendChild(CHECK_ICONS[options.tone]());
    main.appendChild(el("strong", "check-title", title));
    main.appendChild(el("span", `pill check-badge ${options.tone}`, options.label));
    const meta = summary.appendChild(el("span", "check-meta"));
    const duration = checkDuration(options.duration);
    if (duration && options.duration !== 0) meta.appendChild(el("span", "muted mono", duration));
    if (host.canUpdateContext()) meta.appendChild(attachButton(`${title} (${taskId})`, options.getText));
    meta.appendChild(el("span", "check-chevron")).appendChild(icons.chevronRight());
    return row.appendChild(el("div", "check-body"));
  };

  if (prechecks) {
    const counts = t("checkCounts", { passed: prechecks.passed_count, failed: prechecks.failed_count });
    const body = addRow("prechecks", t("prechecks"), {
      label: counts,
      tone: prechecks.all_passed ? "ok" : prechecks.action === "warn" ? "warn" : "danger",
      defaultOpen: !prechecks.all_passed,
      duration: sumCheckDurations(prechecks.results),
      getText: () => [
        `${t("checkContextTitle", { label: t("prechecks"), taskId })} · ${counts}`,
        ...prechecks.results.map((item) =>
          `${t("checkContextStatus", { name: item.name, status: resultStatus(item) })}\n$ ${item.command.join(" ")}\n${t("matchedFiles", { files: item.matched_files.join(t("listSeparator")) })}\n${item.output_tail}`
        ),
      ].join("\n\n"),
    });
    for (const item of prechecks.results) {
      const title = item.command.length ? `$ ${item.command.join(" ")} · ${item.name}` : item.name;
      renderCheckResult(body, title, item, item.matched_files);
    }
  }

  if (preflight) {
    const body = addRow("commitPreflight", t("commitPreflight"), {
      label: preflight.all_passed ? t("passed") : t("checkNeedsAction"),
      tone: preflight.all_passed ? "ok" : "danger",
      defaultOpen: !preflight.all_passed,
      duration: sumCheckDurations(preflight.results),
      getText: () => [
        t("checkContextTitle", { label: t("commitPreflight"), taskId }),
        preflight.commit_subject,
        preflight.reason,
        ...preflight.results.map((hook) => `${t("checkContextStatus", { name: hook.name, status: resultStatus(hook) })}\n${hook.output_tail}`),
      ].filter(Boolean).join("\n\n"),
    });
    body.appendChild(el("div", "mono", preflight.commit_subject));
    if (preflight.reason) body.appendChild(el("pre", "raw-pre", preflight.reason));
    for (const hook of preflight.results) renderCheckResult(body, hook.name, hook);
  }

  if (verification || hostPassed != null) {
    const results = verification?.results ?? [];
    const stale = verification?.snapshot_matches === false;
    const status = stale ? t("staleHostVerification")
      : hostPassed === true ? t("passed") : hostPassed === false ? t("didNotPass") : t("notRun");
    const counts = verification?.passed_count != null && verification.total != null
      ? `${verification.passed_count}/${verification.total} ` : "";
    const body = addRow("hostVerification", t("hostVerification"), {
      label: counts + status,
      tone: stale ? "warn" : hostPassed === true ? "ok" : hostPassed === false ? "danger" : "muted",
      defaultOpen: stale || hostPassed === false,
      duration: sumCheckDurations(results),
      getText: () => {
        const failed = results.filter((result) => !result.passed || result.cancelled || result.timed_out);
        const selected = !failed.length ? results : failed;
        return [
          `${t("checkContextTitle", { label: t("hostVerification"), taskId })} · ${counts}${status}`,
          formatVerifyContext(taskId, selected),
        ].join("\n\n");
      },
    });
    for (const result of results) {
      const cmd = Array.isArray(result.command) ? result.command.join(" ") : result.command;
      const attach = results.length > 1 && host.canUpdateContext()
        ? attachButton(t("verifyCheckLabel", { status: resultStatus(result), command: cmd.slice(0, 40) }), () => formatVerifyContext(taskId, [result]))
        : undefined;
      renderCheckResult(body, `$ ${cmd}`, result, undefined, attach);
    }
  }

  if (review && hasReview) {
    const escalated = review.decision === "escalated";
    const defaultOpen = review.verdict !== "approve" || audit === false || escalated
      || Boolean(review.escalation_reason) || Boolean(review.rework_instruction);
    const decision = escalated ? t("policyEscalation") : review.decision && approvalDecisionLabel(review.decision);
    const verdict = review.verdict && (reviewVerdictLabel(review.verdict) || review.verdict);
    const risk = review.risk_level && (reviewRiskLabel(review.risk_level) || t("riskOther", { risk: review.risk_level }));
    const agreesOnEscalation = review.verdict === "escalate" && escalated;
    const outcome = agreesOnEscalation ? verdict
      : [verdict && `Reviewer ${verdict}`, decision].filter(Boolean).join(" · ") || t("awaitingReview");
    const usage = active.usage?.reviewer;
    const body = addRow("aiReview", t("aiReview"), {
      label: [risk, outcome, testAuditLabel(audit)].filter(Boolean).join(" · "),
      tone: review.verdict === "reject" ? "danger" : defaultOpen ? "warn" : "ok",
      defaultOpen,
      duration: usage?.duration_sec,
      getText: () => formatReviewContext(taskId, review),
    });
    const model = review.reviewer_model || review.model;
    const effort = review.reviewer_effort || review.effort;
    const meta = [
      model && `$ ${model}`,
      effort && `effort=${effort}`,
      usage && (usage.input_tokens || usage.output_tokens) &&
        `${usage.input_tokens} in · ${usage.output_tokens} out tokens`,
    ].filter(Boolean).join(" · ");
    if (meta) body.appendChild(el("div", "muted mono small", meta));
    if (agreesOnEscalation) body.appendChild(el("div", "muted small", t("decisionEscalated")));
    if (review.summary) {
      const summary = getLocale() === "en" ? translateReviewSummary(review.summary) : review.summary;
      renderRichSummary(body.appendChild(el("div", "rich-text")), summary, onFileClick);
    }
    if (review.escalation_reason && review.escalation_reason !== review.summary) {
      renderApprovalReason(body, { kind: "escalation", label: t("escalationReason"), text: review.escalation_reason });
    }
    if (review.rework_instruction) {
      const rework = body.appendChild(el("div", "sub-box"));
      rework.appendChild(el("div", "label", t("reviewerRework")));
      renderRichSummary(rework.appendChild(el("div", "rich-text")), review.rework_instruction, onFileClick);
    }
  }
}

export interface BriefCallbacks {
  rpc: HarnessRpc;
  host: HostBridge;
  onBackToDashboard: () => void;
  onOpenRetry: (taskId: string) => void;
  onRefresh: (afterDecision?: boolean) => Promise<void>;
  onRerender: () => void;
  onLocaleChange: (next: Locale) => void;
}

function renderRollbackActions(
  task: TaskRecord & { last_event_seq?: number }, round: number, state: BriefViewState, cb: BriefCallbacks
): HTMLElement {
  const submit = async (mode: "rework" | "prepare_approval") => {
    if (state.submitting) return;
    const note = mode === "rework" ? state.rollbackDraft.trim() || null : null;
    let request = state.rollbackRequest;
    if (!request || request.task_id !== task.task_id || request.target_round !== round ||
        request.mode !== mode || request.steer_note !== note || request.expected_event_seq !== task.last_event_seq) {
      request = {
        task_id: task.task_id, target_round: round, mode, steer_note: note, expected_event_seq: task.last_event_seq,
        request_id: globalThis.crypto?.randomUUID?.() ?? `rollback-${Date.now()}-${Math.random().toString(36).slice(2)}`,
      };
      state.rollbackRequest = request;
    }
    state.submitting = true;
    state.rollbackAction = null;
    state.feedback = null;
    cb.onRerender();
    try {
      const result = await cb.rpc.rollbackRound(request);
      if (!result.ok || result.error || !result.task) {
        state.feedback = result.signInRequired ? signInNotice() : { tone: "danger", text: () => t("rollbackError", { error: result.error ? translateTaskError(result.error) : t("unknownError") }) };
        return;
      }
      state.rollbackRequest = null;
      state.selectedRound = "latest";
      state.rollbackDraft = "";
      state.reworkOpen = false;
      state.steerDraft = "";
      state.rejectApprovalId = null;
      state.diffState = null;
      const outcome = mode === "rework"
        ? message("rollbackReworkDone", { round })
        : message("rollbackApprovalDone", { round });
      state.feedback = { tone: "ok", text: outcome };
      await cb.onRefresh(true);
    } catch (err) {
      state.feedback = { tone: "danger", text: message("rollbackCallError", { error: String(err) }) };
    } finally {
      state.submitting = false;
      cb.onRerender();
    }
  };

  const card = el("div", "checkpoint-actions");
  card.appendChild(el("div", "label", t("checkpointRollback")));
  const actions = card.appendChild(el("div", "action-row"));
  const reworkOpen = state.rollbackAction === "rework";
  const rework = actions.appendChild(el("button", "btn btn-sm", t("rollbackRework", { round })));
  rework.type = "button";
  rework.disabled = state.submitting;
  rework.setAttribute("aria-expanded", String(reworkOpen));
  rework.addEventListener("click", () => {
    if (state.rollbackRequest?.mode === "prepare_approval") state.rollbackRequest = null;
    state.rollbackAction = reworkOpen ? null : "rework";
    cb.onRerender();
    if (!reworkOpen) document.getElementById("checkpoint-steer-draft")?.focus();
  });

  const armed = state.rollbackAction === "prepare_approval";
  const prepare = actions.appendChild(el(
    "button", `btn btn-sm${armed ? " btn-warn" : ""}`,
    armed ? t("rollbackApprovalConfirm", { round }) : t("rollbackApproval", { round })
  ));
  prepare.type = "button";
  prepare.disabled = state.submitting;
  prepare.addEventListener("click", () => {
    if (state.rollbackRequest?.mode === "rework") state.rollbackRequest = null;
    if (armed) {
      void submit("prepare_approval");
    } else {
      state.rollbackAction = "prepare_approval";
      cb.onRerender();
      document.getElementById("checkpoint-prepare")?.focus();
    }
  });
  prepare.id = "checkpoint-prepare";

  if (reworkOpen) {
    const drawer = card.appendChild(el("div", "rework-drawer"));
    const label = drawer.appendChild(el("label", "label", t("optionalSteering")));
    label.htmlFor = "checkpoint-steer-draft";
    const input = drawer.appendChild(el("textarea", "textarea"));
    input.id = label.htmlFor;
    input.rows = 2;
    input.value = state.rollbackDraft;
    input.addEventListener("input", () => {
      if (state.rollbackRequest && state.rollbackRequest.steer_note !== (input.value.trim() || null)) {
        state.rollbackRequest = null;
      }
      state.rollbackDraft = input.value;
    });
    const confirm = drawer.appendChild(el("button", "btn btn-sm btn-warn", t("rollbackReworkConfirm", { round })));
    confirm.type = "button";
    confirm.disabled = state.submitting;
    confirm.addEventListener("click", () => void submit("rework"));
  }
  if (armed) card.appendChild(el("div", "alert warn", t("rollbackWarning", { round })));
  return card;
}

function iconButton(className: string, label: string, icon: SVGSVGElement): HTMLButtonElement {
  const button = el("button", `${className} icon-label`);
  button.type = "button";
  button.append(icon, document.createTextNode(label));
  return button;
}

function renderPendingApproval(
  root: HTMLElement, task: TaskRecord, approval: ApprovalRecord, review: AiReview | null | undefined,
  state: BriefViewState, cb: BriefCallbacks, zeroDiff: boolean
): void {
  const reviewBypassed = approval.review_bypassed === true;
  const steps = zeroDiff ? { ...APPROVAL_STEPS, approve: APPROVE_COMPLETION_STEPS } : APPROVAL_STEPS;
  const mergeError = task.merge_error?.trim();
  const rejectArmed = state.rejectApprovalId === approval.approval_id;
  const skipArmed = state.skipReviewApprovalId === approval.approval_id;
  if (state.submittingPhase === "settled" && state.settledFeedback) {
    const { tone, text } = state.settledFeedback;
    const settled = root.appendChild(el("section", `card spotlight is-settled tone-${tone}`));
    settled.setAttribute("role", "status");
    const status = settled.appendChild(el("div", "approval-step icon-label"));
    status.append(tone === "ok" ? icons.checkCircle() : icons.infoCircle(), el("strong", "", text()));
    status.appendChild(el("span", "muted approval-sync", t("syncingStatus")));
    return;
  }

  const activeAction = state.submittingPhase === "resolving" ? state.submittingAction : null;
  const spot = root.appendChild(el("section", `card spotlight tone-warn is-pending${activeAction ? " is-submitting" : ""}`));
  const toolbar = spot.appendChild(el("div", "row-between spotlight-toolbar"));
  const titleGroup = toolbar.appendChild(el("div", "pill-row spotlight-head"));
  titleGroup.appendChild(el("h2", "card-title", t("approvalRequired")));
  const status = titleGroup.appendChild(el("span", "pill status-pill warn", approvalDecisionLabel(approval.status)));
  if (approval.resolution_source) status.title = approval.resolution_source;
  const remaining = approvalRemaining(approval);
  if (remaining !== undefined) {
    const countdown = el("span", "pill countdown-pill warn", t("countdown", { time: formatDuration(remaining) }));
    countdown.id = "brief-countdown";
    titleGroup.appendChild(countdown);
  }
  if (activeAction) {
    const step = spot.appendChild(el("div", "approval-step muted", t(steps[activeAction].active)));
    step.setAttribute("role", "status");
  }
  if (reviewBypassed) {
    const warning = spot.appendChild(el("div", "alert warn review-gate-warning",
      t("reviewGateWarning", { reason: reviewGateReason(approval) })));
    warning.setAttribute("role", "alert");
  }

  const reason = resolveApprovalReason(task, approval, review);
  const coveredByWarning = (reviewBypassed || mergeError) && !resolveExplicitEscalationReason(task, approval, review);
  if (reason && !coveredByWarning) renderApprovalReason(spot, reason, true);

  const decisionButton = (
    decision: ApprovalDecision, className: string, label: string, icon: () => SVGSVGElement, fromDrawer = false
  ) => {
    const isActive = activeAction === decision && state.submittingFromDrawer === fromDrawer;
    const spinner = isActive ? icons.loader() : icon();
    if (isActive) spinner.classList.add("is-spinning");
    const button = iconButton(className, isActive
      ? (fromDrawer ? t("sendingRework") : t(steps[decision].button)) : label, spinner);
    button.disabled = state.submitting;
    if (isActive) button.classList.add("approval-action-active");
    return button;
  };

  const clearSubmission = () => {
    state.submitting = false;
    state.submittingAction = null;
    state.submittingFromDrawer = false;
    state.submittingPhase = null;
    state.settledFeedback = null;
  };

  const submitDecision = async (decision: ApprovalDecision, note?: string, fromDrawer = false) => {
    const latest = state.payload?.approval ?? state.payload?.task?.approval;
    if (state.submitting || state.syncError || latest?.approval_id !== approval.approval_id ||
        !latest.is_pending || state.payload?.task?.status !== "waiting_for_approval") return;
    if (approvalRemaining(latest) === 0) {
      cb.onRerender();
      await cb.onRefresh();
      return;
    }
    if (decision === "approve" && reviewBypassed && !skipArmed) {
      state.skipReviewApprovalId = approval.approval_id;
      state.rejectApprovalId = null;
      state.feedback = { tone: "warn", text: message(zeroDiff ? "skipReviewCompleteWarning" : "skipReviewWarning") };
      cb.onRerender();
      return;
    }
    if (decision === "reject" && !rejectArmed) {
      state.skipReviewApprovalId = null;
      state.rejectApprovalId = approval.approval_id;
      state.feedback = { tone: "warn", text: message("discardWarning") };
      cb.onRerender();
      return;
    }
    if (decision === "rework" && !(note || "").trim()) {
      state.feedback = { tone: "warn", text: message("steeringRequired") };
      cb.onRerender();
      return;
    }
    state.submitting = true;
    state.submittingAction = decision;
    state.submittingFromDrawer = fromDrawer;
    state.submittingPhase = "resolving";
    state.rejectApprovalId = null;
    state.skipReviewApprovalId = null;
    state.feedback = null;
    cb.onRerender();
    try {
      const cleanNote = (note || "").trim();
      const res = await cb.rpc.resolveApproval({
        task_id: task.task_id,
        approval_id: approval.approval_id,
        decision,
        steer_note: decision === "rework" ? cleanNote : null,
        ...(decision === "approve" && reviewBypassed ? { confirm_skip_review: true } : {}),
      });
      const settled = res.ok === true && !res.error;
      if (!settled) {
        state.feedback = res.signInRequired ? signInNotice() : { tone: "danger", text: () => t("approvalFailed", { error: res.error ? translateTaskError(res.error) : t("unknownError") }) };
        if (decision !== "approve") return;
      } else {
        const outcome = message(steps[decision].outcome);
        state.reworkOpen = false;
        state.steerDraft = "";
        state.submittingPhase = "settled";
        state.settledFeedback = { tone: decision === "reject" ? "warn" : "ok", text: outcome };
        state.feedback = { tone: "ok", text: outcome };
        cb.onRerender();
      }
      state.animateResolved = settled;
      await cb.onRefresh(true);
    } catch (err) {
      state.feedback = { tone: "danger", text: message("approvalCallError", { error: String(err) }) };
    } finally {
      clearSubmission();
      cb.onRerender();
    }
  };

  if (mergeError) {
    const failure = spot.appendChild(el("div", "alert danger merge-failure"));
    failure.setAttribute("role", "alert");
    failure.appendChild(el("strong", "", t("mergeFailedTitle")));
    failure.appendChild(el("pre", "raw-pre", mergeError));
    const button = failure.appendChild(decisionButton("rework", "btn", t("reworkMergeFailure"), icons.rotateCcw));
    button.addEventListener("click", () => void submitDecision("rework", t("reworkMergeInstruction", { error: mergeError })));
  }

  const actions = toolbar.appendChild(el("div", "action-row decision-actions"));
  if (reviewBypassed && approval.can_continue_review) {
    const continueBtn = actions.appendChild(decisionButton("continue_review", "btn btn-success", t("continueReview"), icons.shieldCheck));
    continueBtn.addEventListener("click", () => void submitDecision("continue_review"));
  }
  const approveLabel = zeroDiff
    ? reviewBypassed ? (skipArmed ? t("confirmSkipReviewComplete") : t("skipReviewComplete")) : t("approveCompletion")
    : reviewBypassed ? (skipArmed ? t("confirmSkipReview") : t("skipReview")) : t("approveMerge");
  const approveBtn = decisionButton("approve", reviewBypassed ? "btn btn-warn" : "btn btn-success", approveLabel, icons.check);
  approveBtn.addEventListener("keydown", (event) => {
    if (reviewBypassed && event.repeat && (event.key === "Enter" || event.key === " ")) event.preventDefault();
  });
  approveBtn.addEventListener("click", (event) => {
    if (!reviewBypassed || !(event.detail > 1)) void submitDecision("approve");
  });
  actions.appendChild(approveBtn);

  const reworkBtn = iconButton(`btn btn-warn${state.reworkOpen ? " active" : ""}`, state.reworkOpen ? t("hideRework") : t("requestRework"), icons.rotateCcw());
  reworkBtn.disabled = state.submitting;
  reworkBtn.setAttribute("aria-expanded", String(state.reworkOpen));
  reworkBtn.addEventListener("click", () => {
    state.reworkOpen = !state.reworkOpen;
    state.rejectApprovalId = null;
    state.skipReviewApprovalId = null;
    state.feedback = null;
    cb.onRerender();
    if (state.reworkOpen) document.getElementById("brief-steer-draft")?.focus();
  });
  actions.appendChild(reworkBtn);

  const rejectBtn = decisionButton("reject", `btn btn-danger${rejectArmed ? " is-armed" : ""}`,
    rejectArmed ? t("confirmDiscard") : t("discard"), icons.x);
  rejectBtn.addEventListener("keydown", (event) => {
    if (event.repeat && (event.key === "Enter" || event.key === " ")) event.preventDefault();
  });
  rejectBtn.addEventListener("click", (event) => {
    if (!(event.detail > 1)) void submitDecision("reject");
  });
  actions.appendChild(rejectBtn);

  if (state.reworkOpen) {
    const drawer = spot.appendChild(el("div", "rework-drawer"));
    const label = drawer.appendChild(el("label", "label", t("steering")));
    label.htmlFor = "brief-steer-draft";
    const textarea = el("textarea", "textarea");
    textarea.id = label.htmlFor;
    textarea.rows = 3;
    textarea.placeholder = t("steeringPlaceholder");
    textarea.value = state.steerDraft;
    textarea.disabled = state.submitting;
    textarea.addEventListener("input", () => {
      state.steerDraft = textarea.value;
    });
    drawer.appendChild(textarea);

    const quickRow = drawer.appendChild(el("div", "chip-row"));
    for (const key of QUICK_STEERS) {
      const preset = t(key);
      const qBtn = el("button", "chip-btn", preset);
      qBtn.type = "button";
      qBtn.disabled = state.submitting;
      qBtn.addEventListener("click", () => {
        state.steerDraft = state.steerDraft ? `${state.steerDraft}\n${preset}` : preset;
        cb.onRerender();
      });
      quickRow.appendChild(qBtn);
    }

    const rwActions = drawer.appendChild(el("div", "action-row"));
    const sendRw = decisionButton("rework", "btn btn-warn", t("sendRework"), icons.rotateCcw, true);
    sendRw.addEventListener("click", () => void submitDecision("rework", state.steerDraft, true));
    rwActions.appendChild(sendRw);
  }
}

function renderApprovalStamp(
  task: TaskRecord & { finished_at?: number | null }, active: TaskRound, approval: ApprovalRecord,
  status: string, animate: boolean
) {
  const autoApproved = status === "approved" &&
    (active.ai_review?.decision === "auto_approved" || task.ai_review?.decision === "auto_approved");
  const locale = getLocale();
  const stampKey = autoApproved ? "auto_approved"
    : status === "approved" && isZeroDiffApproval(active, approval) ? "approved_completion" : status;
  const stampVerdict = APPROVAL_STAMP_VERDICTS.get(stampKey);
  const [subtitle, label] = stampVerdict?.[locale] ?? [status.toUpperCase().slice(0, 10), approvalDecisionLabel(status)];
  const tone = stampVerdict?.tone ?? "muted";
  const verdict = t("stampVerdict", { label });
  const fullTime = formatFullDateTime(approval.resolved_at ?? active.finished_at ?? task.finished_at);
  const stamp = el("span", `approval-stamp tone-${tone}${animate ? " is-stamping" : ""}`);
  stamp.setAttribute("role", "img");
  stamp.setAttribute("aria-label", verdict);
  stamp.title = [verdict, fullTime, approval.resolution_source].filter(Boolean).join(" · ");

  function appendSvg<K extends keyof SVGElementTagNameMap>(parent: Node, tag: K, attributes: Record<string, string>) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
    return parent.appendChild(node);
  }

  const svg = appendSvg(stamp, "svg", { viewBox: "0 0 88 88", width: "90", height: "90", "aria-hidden": "true" });
  const defs = appendSvg(svg, "defs", {});
  const filterId = "approval-stamp-ink";
  const filter = appendSvg(defs, "filter", { id: filterId });
  appendSvg(filter, "feTurbulence", { type: "fractalNoise", baseFrequency: "0.55", numOctaves: "2", result: "grain" });
  appendSvg(filter, "feDisplacementMap", {
    in: "SourceGraphic", in2: "grain", scale: "0.85", xChannelSelector: "R", yChannelSelector: "G",
  });
  const ink = appendSvg(svg, "g", { filter: `url(#${filterId})` });
  const rings = appendSvg(ink, "g", { fill: "none", stroke: "currentColor" });
  appendSvg(rings, "circle", { cx: "44", cy: "44", r: "40", "stroke-width": "2.4" });
  appendSvg(rings, "circle", {
    cx: "44", cy: "44", r: "35.5", "stroke-width": "1", "stroke-dasharray": "2.2 2.2", opacity: "0.72",
  });
  appendSvg(rings, "path", { d: "M12 33h64M12 55h64", "stroke-width": "1.2", opacity: "0.82" });

  const text = appendSvg(ink, "g", { fill: "currentColor", "text-anchor": "middle" });
  const subtitleText = appendSvg(text, "text", { class: "approval-stamp-subtitle", x: "44", y: "25.5" });
  subtitleText.textContent = subtitle;
  if (locale === "en" && subtitle.length >= 9) {
    subtitleText.setAttribute("textLength", "50");
    subtitleText.setAttribute("lengthAdjust", "spacingAndGlyphs");
  }
  const verdictText = appendSvg(text, "text", { class: "approval-stamp-verdict", x: "44", y: "49" });
  verdictText.textContent = label;
  if (label.length > 5) {
    verdictText.setAttribute("textLength", "60");
    verdictText.setAttribute("lengthAdjust", "spacingAndGlyphs");
  }
  // Drop the year and seconds to fit the date inside the inner ring.
  appendSvg(text, "text", { class: "approval-stamp-time", x: "44", y: "67.5" }).textContent =
    fullTime.slice(-14, -3) || "★ ★ ★";
  return { stamp, label, tone };
}

function renderFailedTask(root: HTMLElement, task: TaskRecord, state: BriefViewState, cb: BriefCallbacks): void {
  const errCard = root.appendChild(el("section", "card spotlight tone-danger"));
  errCard.appendChild(el("div", "alert danger", task.error
    ? translateTaskError(task.error) : t("taskStatus", { status: taskStatusLabel(task.status) })));
  renderRecoveryActions(errCard, task, state, cb);
}

function renderRecoveryActions(root: HTMLElement, task: TaskRecord, state: BriefViewState, cb: BriefCallbacks): void {
  if (task.kind !== "cli_exec") return;
  renderRecovery(root.appendChild(el("div", "action-row")), task, {
    ...cb, onFeedback: (feedback) => { state.feedback = feedback; },
  }, { disabled: state.submitting || Boolean(state.syncError) });
}

function renderActivityTab(
  panel: HTMLElement, task: TaskRecord, isLive: boolean, state: BriefViewState, cb: BriefCallbacks
): void {
  panel.classList.add("brief-activity-tab");
  if (task.live_activity?.recent?.length) panel.appendChild(renderLiveActivity(task, isLive));
  const tabBody = panel.appendChild(el("section", "card brief-activity-card"));
  const spec = task.cli_spec ?? {};
  const contract = [
    ["repo", spec.repo_root],
    ["branch", task.worktree_branch],
    ["allowed", spec.allowed_paths],
    ["forbidden", spec.forbidden_paths],
  ] as const;
  const contractFields = contract.filter(([, value]) => value);
  if (contractFields.length) {
    const section = tabBody.appendChild(el("section", "workspace-contract"));
    section.appendChild(el("h2", "brief-section-title", t("workspaceContract")));
    const fields = section.appendChild(el("dl", "brief-contract mono"));
    for (const [name, value] of contractFields) {
      fields.appendChild(el("dt", "muted", name));
      if (Array.isArray(value)) {
        const paths = fields.appendChild(el("dd", "contract-paths"));
        const tone = name === "forbidden" && value.length ? " is-forbidden" : "";
        for (const path of value.length ? value : ["[]"]) {
          paths.appendChild(el("span", `contract-path-chip mono${tone}`, path));
        }
      } else {
        fields.appendChild(el("dd", "", value));
      }
    }
  }

  if (task.steering_messages?.length) {
    const steerSec = tabBody.appendChild(el("div", "brief-section"));
    steerSec.appendChild(el("h2", "brief-section-title", t("reworkHistory", { count: task.steering_messages.length })));
    const ul = steerSec.appendChild(el("ul", "event-list"));
    for (const s of task.steering_messages) {
      ul.appendChild(el("li", "", `#${s.seq ?? ""} ${s.instruction || ""}`));
    }
  }

  const evHead = tabBody.appendChild(el("div", "row-between brief-section"));
  const events = task.events || [];
  const filtered = state.showRawEvents ? events : events.filter((e) => !isRawEvent(e));
  evHead.appendChild(
    el("h2", "brief-section-title", t("taskEvents", { shown: filtered.length, total: task.events_total ?? events.length }))
  );
  const rawToggle = el("button", "btn btn-sm", state.showRawEvents ? t("hideRawEvents") : t("showRawEvents"));
  rawToggle.type = "button";
  rawToggle.addEventListener("click", () => {
    state.showRawEvents = !state.showRawEvents;
    cb.onRerender();
  });
  evHead.appendChild(rawToggle);

  const list = tabBody.appendChild(el("ul", "event-list"));
  if (!filtered.length) {
    list.appendChild(el("li", "muted", t("noEvents")));
  } else {
    for (const ev of [...filtered].reverse()) {
      const li = list.appendChild(el("li", "event-item"));
      const time = li.appendChild(el("time", "mono muted", formatTime24(ev.timestamp)));
      const fullTime = formatFullDateTime(ev.timestamp);
      if (fullTime) time.title = fullTime;
      const type = ev.event_type || "event";
      li.appendChild(el("span", `pill mono ${TASK_EVENT_TONES.get(type) ?? "muted"}`, type));
      const summary = ev.message || "";
      li.appendChild(el("span", "", getLocale() === "en"
        ? translateReviewSummary(translateActivitySummary(translateTaskError(summary))) : summary));
    }
  }
}

function showBriefTab(state: BriefViewState, key: BriefViewState["activeTab"], rerender: () => void): void {
  const wasScrolled = window.scrollY > 0;
  state.activeTab = key;
  rerender();
  const tab = document.getElementById(`brief-tab-${key}`);
  tab?.focus({ preventScroll: true });
  const tabs = tab?.parentElement;
  const panel = document.getElementById("brief-panel");
  if (wasScrolled && tabs && panel) {
    const delta = panel.getBoundingClientRect().top - tabs.offsetHeight;
    // Keep the beginning of the new panel below the sticky tab bar without jumping downward.
    if (delta < 0) window.scrollBy({ top: delta, behavior: "instant" });
  }
}

function renderPrTabs(
  tabs: HTMLElement, state: BriefViewState, fileCount: number, activityCount: number,
  rerender: () => void
): void {
  tabs.setAttribute("role", "tablist");
  tabs.setAttribute("aria-label", t("taskDetails"));
  const items = [
    { key: "overview", label: t("overviewTab"), icon: icons.fileText },
    { key: "diff", label: t("diffTab"), icon: icons.code, count: fileCount },
    { key: "activity", label: t("activityTab"), icon: icons.activity, count: activityCount },
  ] as const;
  const activate = (key: BriefViewState["activeTab"]) => {
    if (state.activeTab !== key) showBriefTab(state, key, rerender);
  };
  for (const [index, { key, label, icon, ...badge }] of items.entries()) {
    const selected = state.activeTab === key;
    const tab = tabs.appendChild(iconButton("pr-tab", label, icon()));
    tab.id = `brief-tab-${key}`;
    tab.setAttribute("role", "tab");
    tab.setAttribute("aria-selected", String(selected));
    tab.setAttribute("aria-controls", "brief-panel");
    tab.tabIndex = selected ? 0 : -1;
    if ("count" in badge) tab.appendChild(el("span", "count-badge", badge.count));
    tab.addEventListener("click", () => activate(key));
    tab.addEventListener("keydown", (event) => {
      const last = items.length - 1;
      const next = { ArrowLeft: (index + last) % items.length, ArrowRight: (index + 1) % items.length, Home: 0, End: last };
      if (!Object.hasOwn(next, event.key)) return;
      event.preventDefault();
      activate(items[next[event.key as keyof typeof next]].key);
    });
  }
}

function renderChangedFiles(
  container: HTMLElement, files: string[], statText: string, onDiff: (file: string) => void, onOpenFile: FileClickHandler
): void {
  if (!files.length) return;
  const stat = parseDiffStat(statText, files);
  const stats = new Map(stat?.entries.map((entry) => [entry.path, entry]));
  const section = container.appendChild(el("section", "brief-section changed-files"));
  section.appendChild(el("h3", "brief-section-title", t("changedFiles", { count: files.length })));
  const list = section.appendChild(el("ul", "brief-file-list"));
  if (stat) list.setAttribute("style", `--diff-stat-number-width: ${stat.numberWidth}ch`);
  for (const path of files) {
    const row = list.appendChild(el("li", "brief-file-row"));
    const diff = row.appendChild(iconButton("brief-file-link mono", path, icons.fileText()));
    diff.title = t("viewFileDiff", { path });
    diff.addEventListener("click", () => onDiff(path));
    row.addEventListener("click", (event) => {
      if (event.target === row) onDiff(path);
    });

    const entry = stats.get(path);
    if (entry) {
      const values = row.appendChild(renderDiffStatValues(entry, true));
      values.addEventListener("click", () => onDiff(path));
    }

    const open = row.appendChild(el("button", "btn btn-xs brief-file-open"));
    open.type = "button";
    open.title = t("openFileTitle", { path });
    open.setAttribute("aria-label", open.title);
    open.appendChild(icons.externalLink());
    open.addEventListener("click", () => void onOpenFile(path));
  }
}

// Timers can be throttled while a host hides the pane or another tab is active.
export function approvalRemaining(approval: ApprovalRecord): number | undefined {
  if (typeof approval.expires_at !== "number") return approval.remaining_sec;
  return Math.max(0, Math.ceil(approval.expires_at - Date.now() / 1000));
}

export function renderBriefView(
  root: HTMLElement,
  state: BriefViewState,
  cb: BriefCallbacks
): void {
  const focused = document.activeElement;
  const focusedLocale = focused?.classList.contains("locale-toggle");
  const focusedTab = focused?.classList.contains("pr-tab") ? focused.id : null;
  const focusedDiffControl = focused?.closest(".diff-mode-tabs, .diff-stat-list") ? focused.id : null;
  root.replaceChildren();
  const payload = state.payload;

  const header = root.appendChild(el("header", "top-bar brief-header"));
  const headerLeft = header.appendChild(el("div", "top-bar-left"));
  const backBtn = headerLeft.appendChild(iconButton(
    "btn btn-sm dashboard-action brief-back-btn", state.inlineMode ? t("controlTower") : t("backToDashboard"), icons.chevronLeft()
  ));
  backBtn.addEventListener("click", cb.onBackToDashboard);
  const headerRight = header.appendChild(el("div", "top-bar-right"));
  const appendLocaleToggle = () => {
    const toggle = headerRight.appendChild(renderLocaleToggle(cb.onLocaleChange));
    if (focusedLocale) toggle.focus({ preventScroll: true });
  };

  if (!payload || payload.daemon_conflict || payload.error || !payload.task) {
    appendLocaleToggle();
    headerLeft.appendChild(el("h1", "top-title title", state.taskId ? t("taskHeading", { taskId: state.taskId }) : t("brief")));
    const alert = root.appendChild(el("div", "alert danger"));
    alert.setAttribute("role", "alert");
    if (state.taskId) {
      const retry = headerRight.appendChild(iconButton("btn btn-sm", t("retry"), icons.refresh()));
      retry.addEventListener("click", () => void cb.onRefresh());
    }
    if (payload?.daemon_conflict) {
      alert.setAttribute("role", "alert");
      const message = alert.appendChild(el("div"));
      message.appendChild(el("strong", "", t("daemonConflictTitle")));
      if (payload.error) message.appendChild(el("p", "", translateTaskError(payload.error)));
      message.appendChild(el("p", "", t("briefDaemonRestart")));
      message.appendChild(el("pre", "raw-pre", "python3 ctl.py daemon-stop\npython3 ctl.py daemon-start"));
    } else {
      alert.textContent =
        payload?.daemon_unreachable
          ? t("briefDaemonUnreachable", { url: payload.daemon_url || "http://127.0.0.1:18923" })
          : t("briefError", { error: payload?.error ? translateTaskError(payload.error) : t("taskMissing") });
    }
    return;
  }

  const task = payload.task;
  if (state.rollbackRequest && (state.rollbackRequest.task_id !== task.task_id ||
      state.rollbackRequest.expected_event_seq !== task.last_event_seq)) {
    state.rollbackRequest = null;
    state.rollbackAction = null;
  }
  const approval = payload.approval ?? task.approval ?? null;
  const isPending = task.status === "waiting_for_approval" && approval?.status === "pending" &&
    approval.is_pending === true && Boolean(approval.approval_id);
  const retained = approval?.status === "pending" && (task.status === "failed" || task.status === "cancelled") && task.error !== "approval_expired";
  const resolvedStatus = approval?.status && !isPending && !retained ? visibleApprovalStatus(approval) : null;
  const animateResolved = state.animateResolved;
  const tone = statusTone(task.status);
  const isLive = task.status === "running" || task.status === "queued";
  if (!isLive || state.cancel.armed !== cancelTaskScope(task)) state.cancel.armed = null;
  const spec = task.cli_spec || {};
  const round = resolveRound(task, approval, state.selectedRound);
  const { rounds, active, current, isCurrent, hasOtherRounds } = round;
  const currentNum = current.round;
  const repoRoot = spec.repo_root || null;
  const roundFiles = active.changed_files ?? (isCurrent ? approval?.changed_files : undefined);
  const statText = (active.diff_stat ?? (isCurrent ? approval?.diff_stat : ""))?.trim() ?? "";
  const tabs = !state.inlineMode ? root.appendChild(el("div", "pr-tabs")) : null;

  const setNotice = (tone: "ok" | "warn" | "danger", text: () => string) => {
    state.feedback = { tone, text };
    cb.onRerender();
  };

  const handleOpenFile: FileClickHandler = async (target: string) => {
    const res = await cb.host.openWorkspaceFile(target, repoRoot);
    if (res.outcome === "opened") {
      setNotice("ok", message("openFileOk", { path: res.displayPath }));
    } else if (res.outcome === "copied") {
      setNotice("warn", message("openFileCopied", { path: res.displayPath }));
    } else {
      setNotice("warn", message("openFileFailed", { path: res.displayPath }));
    }
  };

  const latestEdit = isCurrent && isLive
    ? task.live_activity?.recent?.findLast((item) => item.kind === "edit")?.seq : undefined;
  const diffScope = JSON.stringify([task.task_id, active.round, isCurrent, isCurrent ? approval?.approval_id : active.snapshot,
    isCurrent ? [task.status, active.snapshot, latestEdit] : active.checkpoint_ref, roundFiles]);
  if (state.diffState?.scope !== diffScope) {
    const previous = state.diffState;
    const next = createLazyDiffState(task.task_id, roundFiles ?? [], diffScope, isCurrent ? undefined : active.round);
    if (previous) {
      next.viewMode = previous.viewMode;
      if (previous.selectedFile ? next.changedFiles.includes(previous.selectedFile) : previous.changedFiles.length > 0) {
        next.selectedFile = previous.selectedFile;
      }
    }
    state.diffState = next;
  }
  const diffState = state.diffState;
  const files = roundFiles?.length ? roundFiles : diffState.changedFiles;

  const titleWrap = header.appendChild(el("div", "title-wrap"));
  const titleRow = titleWrap.appendChild(el("div", "brief-title-row"));
  const title = task.label || task.task_id;
  const commit = icons.parseCommitTitle(title);
  if (commit) {
    const badge = titleRow.appendChild(el("span", `ctype ${commit.type}`, commit.type));
    badge.setAttribute("aria-hidden", "true");
    if (commit.scope) badge.title = `${commit.type}(${commit.scope})`;
  }
  const heading = titleRow.appendChild(el("h1", "top-title title", commit?.subject ?? title));
  heading.title = title;
  const subPills = titleWrap.appendChild(el("div", "pill-row brief-meta"));
  const statusPill = subPills.appendChild(el("span", `pill status-pill ${tone}${isLive ? " is-live" : ""}`, taskStatusLabel(task.status)));
  const copyId = subPills.appendChild(el("button", "pill mono muted brief-copy-id", task.task_id));
  copyId.type = "button";
  copyId.title = t("copyTaskIdTitle");
  copyId.setAttribute("aria-label", t("copyTaskId", { taskId: task.task_id }));
  copyId.appendChild(icons.copy());
  copyId.addEventListener("click", async () => {
    try {
      const copy = navigator.clipboard?.writeText?.(task.task_id);
      if (!copy) {
        setNotice("warn", message("copyTaskIdUnavailable"));
        return;
      }
      await copy;
      setNotice("ok", message("taskIdCopied", { taskId: task.task_id }));
    } catch {
      setNotice("warn", message("copyTaskIdFailed"));
    }
  });
  const agentTag = [spec.role, spec.model || spec.agent, spec.effort].filter(Boolean).join(" · ");
  if (agentTag) subPills.appendChild(el("span", "pill muted brief-role-meta", agentTag));
  if (spec.role !== "reviewer") {
    const hasReviewerModel = (review?: AiReview | null) => Boolean(review?.reviewer_model || review?.model);
    const review = [active.ai_review, task.ai_review].find(hasReviewerModel)
      || rounds.findLast((r) => hasReviewerModel(r.ai_review))?.ai_review
      || active.ai_review || task.ai_review;
    const reviewerModel = review?.reviewer_model || review?.model;
    // Policy can issue a decision before the reviewer runs.
    const reviewerRan = review?.verdict || review?.summary || (review?.decision &&
      (review === active.ai_review || isCurrent) && active.stage_finished_at?.reviewer != null);
    if (reviewerModel || reviewerRan) {
      const role = spec.review_policy?.reviewer_role;
      const reviewerRole = (typeof role === "string" && role.trim()) || "reviewer";
      const reviewerEffort = review?.reviewer_effort || review?.effort;
      const reviewerTag = [reviewerRole, reviewerModel, reviewerEffort].filter(Boolean).join(" · ");
      subPills.appendChild(el("span", "pill muted brief-role-meta", reviewerTag));
    }
  }
  if (task.rework_count) subPills.appendChild(el("span", "pill warn", t("reworkNumber", { count: task.rework_count })));
  if (approval && resolvedStatus !== null) {
    titleWrap.classList.add("has-approval-stamp");
    const { stamp } = renderApprovalStamp(task, current, approval, resolvedStatus, animateResolved);
    titleWrap.appendChild(stamp);
    statusPill.title = stamp.title;
  }
  state.animateResolved = false;

  if (isLive) {
    const action = titleWrap.appendChild(el("div", "cancel-task-action"));
    const stop = action.appendChild(renderCancelTask(task, state.cancel, {
      ...cb,
      onFeedback: (tone, text) => { state.feedback = { tone, text }; },
    }));
    stop.id = "brief-cancel-task";
    if (state.cancel.armed) appendCancelWarning(action, stop, "brief-cancel-warning");
    if (focused?.id === stop.id && !stop.disabled) stop.focus({ preventScroll: true });
  }

  if (state.inlineMode) {
    const expandBtn = el("button", "btn btn-sm", t("expandFullBrief"));
    expandBtn.type = "button";
    expandBtn.addEventListener("click", () => {
      state.inlineMode = false;
      cb.onRerender();
    });
    headerRight.appendChild(expandBtn);
  }
  const refreshBtn = el("button", "btn btn-sm dashboard-action refresh-action");
  refreshBtn.type = "button";
  refreshBtn.title = t("refresh");
  refreshBtn.setAttribute("aria-label", t("refresh"));
  refreshBtn.appendChild(icons.refresh());
  refreshBtn.addEventListener("click", () => void cb.onRefresh());
  headerRight.appendChild(refreshBtn);
  appendLocaleToggle();

  // Active model context attachment banner
  const attachedLabel = cb.host.getAttachedLabel();
  if (attachedLabel && cb.host.canUpdateContext()) {
    const ctxBanner = root.appendChild(el("div", "alert info row-between"));
    ctxBanner.appendChild(el("span", "", t("attachedContext", { label: attachedLabel })));
    const clearCtxBtn = el("button", "btn btn-xs", t("clearContext"));
    clearCtxBtn.type = "button";
    clearCtxBtn.addEventListener("click", async () => {
      await cb.host.clearModelContext();
      cb.onRerender();
    });
    ctxBanner.appendChild(clearCtxBtn);
  }

  const panel = root.appendChild(el("div", "brief-panel"));
  if (tabs) {
    const activityCount = (task.live_activity?.recent?.length ?? 0) + (task.events_total ?? task.events?.length ?? 0);
    renderPrTabs(tabs, state, files.length, activityCount, cb.onRerender);
    panel.id = "brief-panel";
    panel.setAttribute("role", "tabpanel");
    panel.setAttribute("aria-labelledby", `brief-tab-${state.activeTab}`);
    panel.tabIndex = 0;
    if (focusedTab) document.getElementById(focusedTab)?.focus({ preventScroll: true });
  }
  renderNotice(root, state.feedback, refreshBtn, () => { state.feedback = null; });
  if (task.pending_cleanup?.prune) {
    panel.appendChild(el("div", "alert warn", t("pruneIncomplete"))).setAttribute("role", "status");
  }
  if (state.syncError) {
    const warning = panel.appendChild(el("div", "alert danger row-between"));
    warning.setAttribute("role", "alert");
    warning.appendChild(el("span", "", t("staleBrief", { error: translateTaskError(state.syncError) })));
    const retry = warning.appendChild(iconButton("btn btn-sm", t("retry"), icons.refresh()));
    retry.addEventListener("click", () => void cb.onRefresh());
  }

  if (tabs && state.activeTab === "activity") {
    renderActivityTab(panel, task, isLive, state, cb);
    return;
  }
  if (tabs && state.activeTab === "diff") {
    if (hasOtherRounds) panel.appendChild(el("h2", "brief-section-title", t("roundCodeChanges", { round: active.round })));
    if (statText) {
      const stat = panel.appendChild(el("details", "diff-stat"));
      stat.open = state.diffStatOpen;
      let lastOpen = stat.open;
      stat.addEventListener("toggle", () => {
        if (stat.open === lastOpen) return;
        state.diffStatOpen = lastOpen = stat.open;
      });
      const label = stat.appendChild(el("summary", "icon-label"));
      label.append(icons.chevronDown(), document.createTextNode(t("diffStat")));
      const totals = renderDiffStatSummary(statText);
      if (totals) label.appendChild(totals);
      stat.appendChild(renderDiffStatBody(statText, (file) => {
        state.diffStatOpen = stat.open;
        diffState.selectedFile = file;
        cb.onRerender();
      }, files));
    }
    const repaintDiff = () => {
      if (state.diffState === diffState && state.activeTab === "diff") cb.onRerender();
    };
    renderLazyDiffPanel(panel.appendChild(el("div", "diff-panel")), diffState, files, cb.rpc, repaintDiff, {
      host: cb.host, onOpenFile: handleOpenFile, onNotice: setNotice,
    });
    if (focusedDiffControl) document.getElementById(focusedDiffControl)?.focus({ preventScroll: true });
    return;
  }

  let recoveryMessage: string | undefined;
  if (approval && isPending) {
    if (!isCurrent) {
      const notice = panel.appendChild(el("div", "alert info row-between"));
      notice.appendChild(el("span", "", t("historicalRound", { round: active.round })));
      const follow = notice.appendChild(el("button", "btn btn-sm", t("returnToCurrent", { round: currentNum })));
      follow.addEventListener("click", () => {
        state.selectedRound = "latest";
        state.rollbackAction = null;
        state.rollbackRequest = null;
        cb.onRerender();
      });
    } else if (approvalRemaining(approval) === 0 && !state.submitting) {
      panel.appendChild(el("div", "alert warn", t("approvalExpired"))).setAttribute("role", "status");
    } else if (!state.syncError) {
      renderPendingApproval(panel, task, approval, current.ai_review, state, cb, isZeroDiffApproval(current, approval));
    }
  } else if (approval && resolvedStatus !== null) {
    const reason = resolveExplicitEscalationReason(task, approval, active.ai_review);
    const error = task.error?.trim();
    if (task.status === "cancelled" && ((resolvedStatus === "rejected" && error === "approval_rejected") ||
        (resolvedStatus === "expired" && error === "approval_expired"))) {
      recoveryMessage = translateTaskError(error);
    }
    if (reason || recoveryMessage) {
      const strip = panel.appendChild(el("div", `approval-resolved-strip${animateResolved ? " is-entering" : ""}`));
      if (reason) strip.appendChild(el("span", "approval-evidence", t("escalationEvidence", { reason })));
      if (recoveryMessage) {
        strip.appendChild(el("span", "", recoveryMessage));
        renderRecoveryActions(strip, task, state, cb);
      }
    }
  }
  if (!recoveryMessage && (task.status === "failed" || task.status === "cancelled")) {
    renderFailedTask(panel, task, state, cb);
  }
  if (isLive) panel.appendChild(renderLiveActivity(task, true));

  const summaryCard = panel.appendChild(el("section", "card brief-overview"));
  const sumTop = summaryCard.appendChild(el("div", "row-between brief-overview-head"));
  sumTop.appendChild(el("h2", "card-title", t("overview")));
  if (hasOtherRounds) {
    const switcher = sumTop.appendChild(el("div", "pill-row brief-rounds"));
    switcher.setAttribute("role", "group");
    switcher.setAttribute("aria-label", t("rounds"));
    const roundNumbers = [...new Set([...rounds.map((r) => r.round), currentNum])].sort((a, b) => a - b);
    for (const number of roundNumbers) {
      const isCurrentRound = number === currentNum;
      const key = isCurrentRound ? "latest" : number;
      const selected = number === active.round;
      const btn = el("button", `chip-btn${selected ? " active" : ""}`, `R${number}${isCurrentRound ? " " : ""}`);
      if (isCurrentRound) {
        btn.appendChild(el("span", "brief-round-current", t("currentRound")));
        btn.setAttribute("aria-label", t("currentRoundAria", { round: number }));
        btn.title = t("followRound");
      }
      btn.type = "button";
      btn.disabled = state.submitting;
      btn.setAttribute("aria-pressed", String(selected));
      btn.addEventListener("click", () => {
        if (state.selectedRound !== key) {
          state.rollbackRequest = null;
          if (state.skipReviewApprovalId || state.rejectApprovalId) state.feedback = null;
          state.skipReviewApprovalId = null;
          state.rejectApprovalId = null;
        }
        state.selectedRound = key;
        state.rollbackAction = null;
        state.rollbackDraft = "";
        cb.onRerender();
      });
      switcher.appendChild(btn);
    }
  }
  const roundLedger = renderUsageLedger(active.usage, active.duration_sec);
  if (roundLedger) sumTop.appendChild(roundLedger);

  if (!state.syncError && !task.pending_cleanup && active.checkpoint_ref && task.worktree_path && task.worktree_exists &&
      ["waiting_for_approval", "failed", "cancelled"].includes(task.status) &&
      (!isCurrent || task.status !== "waiting_for_approval")) {
    summaryCard.appendChild(renderRollbackActions(task, active.round, state, cb));
  }
  const flow = summaryCard.appendChild(el("div", "brief-section brief-flow"));
  flow.appendChild(renderPipeline(task, approval, round));
  if (isCurrent && isLive && task.kind !== "cli_exec") {
    flow.appendChild(renderTaskProgress(task.status, task.progress));
  }

  const conclusion = summaryCard.appendChild(el("div", "brief-section brief-conclusion"));
  const summary = active.coder_summary ||
    (isCurrent && !approval?.checkpoint_round && task.status !== "queued" && task.final_message) ||
    t(isCurrent && task.status === "running" ? "executionRunning" : "noSummary");
  renderRichSummary(conclusion.appendChild(el("div", "rich-text")),
    getLocale() === "en" ? translateReviewSummary(summary) : summary, handleOpenFile);


  const openDiff = (file?: string) => {
    if (file) diffState.selectedFile = file;
    state.inlineMode = false;
    showBriefTab(state, "diff", cb.onRerender);
  };
  renderChangedFiles(summaryCard, files, statText, openDiff, handleOpenFile);

  const checkScope = `${task.task_id}:${state.selectedRound}:${active.round}`;
  if (state.checkScope !== checkScope) {
    state.checkScope = checkScope;
    state.checkOpen = {};
  }
  renderChecksCard(summaryCard, task.task_id, active, state.checkOpen, cb.host, handleOpenFile, setNotice);

  if (state.inlineMode) {
    if (files.length || approval?.has_diff || payload.has_diff) {
      const footer = panel.appendChild(el("div", "inline-footer"));
      const label = files.length ? t("showDiffCount", { count: files.length }) : t("showDiff");
      const button = footer.appendChild(iconButton("btn btn-sm", label, icons.code()));
      button.addEventListener("click", () => openDiff());
    }
    return;
  }

  renderGoal(panel, spec.prompt, state, handleOpenFile);
}
